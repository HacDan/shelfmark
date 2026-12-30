// @vitest-environment jsdom

import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { CaptchaChallengeModal } from '../components/CaptchaChallengeModal';
import type { CaptchaChallenge } from '../types';

const mocks = vi.hoisted(() => {
  const listeners = new Map<string, Set<(...args: unknown[]) => void>>();

  return {
    socket: {
      on: vi.fn((event: string, handler: (...args: unknown[]) => void) => {
        const handlers = listeners.get(event) ?? new Set();
        handlers.add(handler);
        listeners.set(event, handlers);
      }),
      off: vi.fn((event: string, handler: (...args: unknown[]) => void) => {
        listeners.get(event)?.delete(handler);
      }),
    },
    emit: (event: string, payload: unknown) => {
      for (const handler of listeners.get(event) ?? []) {
        handler(payload);
      }
    },
    sendCaptchaClick: vi.fn(),
    sendCaptchaDrag: vi.fn(),
    cancelCaptchaChallenge: vi.fn(),
  };
});

vi.mock('../contexts/SocketContext', () => ({
  useSocket: () => ({ socket: mocks.socket, connected: true }),
}));

vi.mock('../services/api', () => ({
  sendCaptchaClick: mocks.sendCaptchaClick,
  sendCaptchaDrag: mocks.sendCaptchaDrag,
  cancelCaptchaChallenge: mocks.cancelCaptchaChallenge,
}));

const challenge: CaptchaChallenge = {
  id: 'c1',
  host: 'welib.gl',
  image: 'data:image/png;base64,AAA',
  revision: 1,
  expires_in: 60,
};

const imageRect = {
  x: 10,
  y: 20,
  left: 10,
  top: 20,
  right: 210,
  bottom: 120,
  width: 200,
  height: 100,
  toJSON: () => ({}),
} as DOMRect;

interface PointerInit {
  clientX: number;
  clientY: number;
  pointerId?: number;
  button?: number;
}

const pointerEvent = (type: string, init: PointerInit): MouseEvent => {
  const event = new MouseEvent(type, {
    bubbles: true,
    cancelable: true,
    button: init.button ?? 0,
    clientX: init.clientX,
    clientY: init.clientY,
  });
  Object.defineProperty(event, 'pointerId', { value: init.pointerId ?? 1 });
  return event;
};

let container: HTMLDivElement | null = null;
let root: Root | null = null;

const getImage = () => {
  const image = document.querySelector<HTMLImageElement>('img[alt^="Security check for"]');
  if (!image) {
    throw new Error('Challenge image not found');
  }
  return image;
};

const getStatus = () =>
  document.querySelector<HTMLElement>('span[aria-live="polite"]')?.textContent ?? '';

const getButton = (label: string) => {
  const button = Array.from(document.querySelectorAll('button')).find(
    (item) => item.textContent?.trim() === label,
  );
  if (!button) {
    throw new Error(`Button "${label}" not found`);
  }
  return button;
};

const setupDragTarget = () => {
  const image = getImage();
  image.getBoundingClientRect = vi.fn(() => imageRect);
  const setPointerCapture = vi.fn();
  image.setPointerCapture = (pointerId: number) => {
    setPointerCapture(pointerId);
  };
  return { image, setPointerCapture };
};

beforeEach(() => {
  vi.clearAllMocks();
  mocks.sendCaptchaClick.mockResolvedValue(undefined);
  mocks.sendCaptchaDrag.mockResolvedValue(undefined);
  mocks.cancelCaptchaChallenge.mockResolvedValue(undefined);
  (
    globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT?: boolean }
  ).IS_REACT_ACT_ENVIRONMENT = true;

  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  act(() => {
    root?.render(<CaptchaChallengeModal />);
  });
  act(() => {
    mocks.emit('captcha_challenge', challenge);
  });
});

afterEach(() => {
  if (root) {
    act(() => {
      root?.unmount();
    });
  }
  root = null;
  container?.remove();
  container = null;
  document.body.innerHTML = '';
});

describe('CaptchaChallengeModal drag wiring', () => {
  it('sends a drag after pointer down, movement past the threshold, and release', async () => {
    const { image, setPointerCapture } = setupDragTarget();

    act(() => {
      image.dispatchEvent(pointerEvent('pointerdown', { clientX: 60, clientY: 45, pointerId: 7 }));
    });
    expect(setPointerCapture).toHaveBeenCalledWith(7);
    expect(getStatus()).toBe('');
    expect(image.className).toContain('cursor-grab');
    expect(mocks.sendCaptchaClick).not.toHaveBeenCalled();
    expect(mocks.sendCaptchaDrag).not.toHaveBeenCalled();

    act(() => {
      image.dispatchEvent(
        pointerEvent('pointermove', { clientX: 160, clientY: 95, pointerId: 99 }),
      );
      image.dispatchEvent(pointerEvent('pointermove', { clientX: 62, clientY: 46, pointerId: 7 }));
    });
    expect(getStatus()).toBe('');
    expect(image.className).not.toContain('cursor-grabbing');

    act(() => {
      image.dispatchEvent(pointerEvent('pointermove', { clientX: 160, clientY: 95, pointerId: 7 }));
    });
    expect(getStatus()).toBe('Release to send the drag.');
    expect(image.className).toContain('cursor-grabbing');

    await act(async () => {
      image.dispatchEvent(pointerEvent('pointerup', { clientX: 160, clientY: 95, pointerId: 7 }));
      await Promise.resolve();
    });
    expect(mocks.sendCaptchaDrag).toHaveBeenCalledTimes(1);
    expect(mocks.sendCaptchaDrag).toHaveBeenCalledWith('c1', 0.25, 0.25, 0.75, 0.75);
    expect(mocks.sendCaptchaClick).not.toHaveBeenCalled();
    expect(getStatus()).toBe('Sending...');
  });

  it('cancels the active challenge from the Cancel button', async () => {
    const cancelButton = getButton('Cancel');

    await act(async () => {
      cancelButton.click();
      await Promise.resolve();
    });

    expect(mocks.cancelCaptchaChallenge).toHaveBeenCalledWith('c1');
    expect(document.querySelector('[data-testid="captcha-challenge-modal"]')).toBeNull();
  });

  it('resets drag state on pointercancel and lostpointercapture without sending', () => {
    const { image } = setupDragTarget();

    act(() => {
      image.dispatchEvent(pointerEvent('pointerdown', { clientX: 60, clientY: 45, pointerId: 7 }));
      image.dispatchEvent(pointerEvent('pointermove', { clientX: 160, clientY: 95, pointerId: 7 }));
    });
    expect(getStatus()).toBe('Release to send the drag.');

    act(() => {
      image.dispatchEvent(
        pointerEvent('pointercancel', { clientX: 160, clientY: 95, pointerId: 99 }),
      );
    });
    expect(getStatus()).toBe('Release to send the drag.');

    act(() => {
      image.dispatchEvent(
        pointerEvent('pointercancel', { clientX: 160, clientY: 95, pointerId: 7 }),
      );
    });
    expect(getStatus()).toBe('');
    expect(image.className).toContain('cursor-grab');

    act(() => {
      image.dispatchEvent(pointerEvent('pointerdown', { clientX: 60, clientY: 45, pointerId: 8 }));
      image.dispatchEvent(pointerEvent('pointermove', { clientX: 160, clientY: 95, pointerId: 8 }));
    });
    expect(getStatus()).toBe('Release to send the drag.');

    act(() => {
      image.dispatchEvent(
        pointerEvent('lostpointercapture', { clientX: 160, clientY: 95, pointerId: 8 }),
      );
    });
    expect(getStatus()).toBe('');
    expect(image.className).toContain('cursor-grab');
    expect(mocks.sendCaptchaDrag).not.toHaveBeenCalled();
    expect(mocks.sendCaptchaClick).not.toHaveBeenCalled();
  });
});
