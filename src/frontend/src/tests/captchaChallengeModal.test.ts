import { io } from 'socket.io-client';
import { describe, expect, it, vi } from 'vitest';

import {
  getCaptchaErrorMessage,
  getCaptchaErrorStatus,
  isCaptchaDragGesture,
  normalizeCaptchaClick,
  normalizeCaptchaDrag,
  removeCaptchaChallenge,
  subscribeToCaptchaEvents,
  upsertCaptchaChallenge,
} from '../components/captchaChallengeModal.helpers';
import type { CaptchaChallenge } from '../types';

const makeChallenge = (overrides: Partial<CaptchaChallenge> = {}): CaptchaChallenge => ({
  id: 'c1',
  host: 'welib.gl',
  image: 'data:image/png;base64,AAA',
  revision: 1,
  expires_in: 60,
  ...overrides,
});

describe('upsertCaptchaChallenge', () => {
  it('adds a new challenge to the queue', () => {
    const first = makeChallenge();
    const second = makeChallenge({ id: 'c2' });

    expect(upsertCaptchaChallenge([first], second)).toEqual([first, second]);
  });

  it('replaces an existing challenge when its image or revision changes', () => {
    const existing = makeChallenge();
    const updated = makeChallenge({
      image: 'data:image/png;base64,BBB',
      revision: 2,
      expires_in: 42,
    });

    const next = upsertCaptchaChallenge([existing], updated);

    expect(next).toEqual([updated]);
    expect(next[0]).not.toBe(existing);
  });

  it('replaces an existing challenge when only its image changes', () => {
    const existing = makeChallenge();
    const updated = makeChallenge({ image: 'data:image/png;base64,CCC' });

    expect(upsertCaptchaChallenge([existing], updated)).toEqual([updated]);
  });

  it('keeps the same queue for an unchanged or malformed challenge', () => {
    const existing = makeChallenge();
    const queue = [existing];

    expect(upsertCaptchaChallenge(queue, makeChallenge())).toBe(queue);
    expect(upsertCaptchaChallenge(queue, null)).toBe(queue);
    expect(upsertCaptchaChallenge(queue, undefined)).toBe(queue);
  });
});

describe('removeCaptchaChallenge', () => {
  it('removes the closed challenge by id', () => {
    const first = makeChallenge();
    const second = makeChallenge({ id: 'c2' });

    expect(removeCaptchaChallenge([first, second], { id: 'c1' })).toEqual([second]);
  });

  it('keeps the same queue for a missing or malformed close event', () => {
    const queue = [makeChallenge()];

    expect(removeCaptchaChallenge(queue, { id: 'missing' })).toBe(queue);
    expect(removeCaptchaChallenge(queue, null)).toBe(queue);
    expect(removeCaptchaChallenge(queue, {})).toBe(queue);
  });
});

describe('normalizeCaptchaClick', () => {
  const rect = { left: 10, top: 20, width: 200, height: 100 };

  it('maps a click to normalized image coordinates', () => {
    expect(normalizeCaptchaClick(110, 70, rect)).toEqual({ x: 0.5, y: 0.5 });
  });

  it('clamps coordinates to the image bounds', () => {
    expect(normalizeCaptchaClick(-100, 500, rect)).toEqual({ x: 0, y: 1 });
    expect(normalizeCaptchaClick(1000, -100, rect)).toEqual({ x: 1, y: 0 });
  });

  it('ignores clicks when the image has no visible size', () => {
    expect(normalizeCaptchaClick(10, 10, { ...rect, width: 0 })).toBeNull();
    expect(normalizeCaptchaClick(10, 10, { ...rect, height: 0 })).toBeNull();
    expect(normalizeCaptchaClick(10, 10, { ...rect, height: Number.NaN })).toBeNull();
  });
});

describe('normalizeCaptchaDrag', () => {
  const rect = { left: 10, top: 20, width: 200, height: 100 };

  it('maps a drag to normalized start and end coordinates', () => {
    expect(normalizeCaptchaDrag(60, 45, 160, 95, rect)).toEqual({
      start_x: 0.25,
      start_y: 0.25,
      end_x: 0.75,
      end_y: 0.75,
    });
  });

  it('clamps drag coordinates to the image bounds', () => {
    expect(normalizeCaptchaDrag(-100, -100, 1000, 1000, rect)).toEqual({
      start_x: 0,
      start_y: 0,
      end_x: 1,
      end_y: 1,
    });
  });

  it('ignores drags when the image has no visible size', () => {
    expect(normalizeCaptchaDrag(10, 10, 20, 20, { ...rect, width: 0 })).toBeNull();
    expect(normalizeCaptchaDrag(10, 10, 20, 20, { ...rect, height: 0 })).toBeNull();
  });
});

describe('isCaptchaDragGesture', () => {
  it('treats movement under the threshold as a click', () => {
    expect(isCaptchaDragGesture(10, 10, 15, 12, 6)).toBe(false);
  });

  it('treats movement at or above the threshold as a drag', () => {
    expect(isCaptchaDragGesture(10, 10, 16, 10, 6)).toBe(true);
    expect(isCaptchaDragGesture(10, 10, 40, 50, 6)).toBe(true);
  });
});

describe('captcha error helpers', () => {
  it('reads an HTTP status from an API error', () => {
    expect(getCaptchaErrorStatus({ status: 404 })).toBe(404);
    expect(getCaptchaErrorStatus({ status: '404' })).toBeUndefined();
    expect(getCaptchaErrorStatus(new Error('boom'))).toBeUndefined();
    expect(getCaptchaErrorStatus(null)).toBeUndefined();
  });

  it('uses the error message when present and falls back otherwise', () => {
    expect(getCaptchaErrorMessage(new Error('Challenge expired'), 'Fallback')).toBe(
      'Challenge expired',
    );
    expect(getCaptchaErrorMessage(new Error('   '), 'Fallback')).toBe('Fallback');
    expect(getCaptchaErrorMessage('failed', 'Fallback')).toBe('Fallback');
  });
});

describe('subscribeToCaptchaEvents', () => {
  it('subscribes both captcha events and unsubscribes the same handlers', () => {
    const socket = io('http://localhost', { autoConnect: false });
    const onChallenge = vi.fn();
    const onClosed = vi.fn();

    const unsubscribe = subscribeToCaptchaEvents(socket, onChallenge, onClosed);

    expect(socket.listeners('captcha_challenge')).toEqual([onChallenge]);
    expect(socket.listeners('captcha_closed')).toEqual([onClosed]);

    const challenge = makeChallenge();
    socket.listeners('captcha_challenge')[0]?.(challenge);
    socket.listeners('captcha_closed')[0]?.({ id: challenge.id });

    expect(onChallenge).toHaveBeenCalledWith(challenge);
    expect(onClosed).toHaveBeenCalledWith({ id: challenge.id });

    unsubscribe();

    expect(socket.listeners('captcha_challenge')).toEqual([]);
    expect(socket.listeners('captcha_closed')).toEqual([]);
    socket.disconnect();
  });
});
