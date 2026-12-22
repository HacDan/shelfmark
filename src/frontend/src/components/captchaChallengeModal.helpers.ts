import type { Socket } from 'socket.io-client';

import type { CaptchaChallenge } from '../types';

export interface CaptchaClosedPayload {
  id?: string;
}

interface CaptchaClickPoint {
  x: number;
  y: number;
}

interface CaptchaClickRect {
  left: number;
  top: number;
  width: number;
  height: number;
}

type CaptchaChallengeHandler = (challenge: CaptchaChallenge | null | undefined) => void;
type CaptchaClosedHandler = (payload: CaptchaClosedPayload | null | undefined) => void;

export const upsertCaptchaChallenge = (
  challenges: CaptchaChallenge[],
  incoming: CaptchaChallenge | null | undefined,
): CaptchaChallenge[] => {
  if (!incoming || typeof incoming.id !== 'string') {
    return challenges;
  }
  const index = challenges.findIndex((item) => item.id === incoming.id);
  if (index === -1) {
    return [...challenges, incoming];
  }
  const existing = challenges[index];
  if (existing.revision === incoming.revision && existing.image === incoming.image) {
    return challenges;
  }
  const next = [...challenges];
  next[index] = { ...existing, ...incoming };
  return next;
};

export const removeCaptchaChallenge = (
  challenges: CaptchaChallenge[],
  payload: CaptchaClosedPayload | null | undefined,
): CaptchaChallenge[] => {
  if (!payload || typeof payload.id !== 'string') {
    return challenges;
  }
  const next = challenges.filter((item) => item.id !== payload.id);
  return next.length === challenges.length ? challenges : next;
};

export const normalizeCaptchaClick = (
  clientX: number,
  clientY: number,
  rect: CaptchaClickRect,
): CaptchaClickPoint | null => {
  if (
    !Number.isFinite(rect.width) ||
    !Number.isFinite(rect.height) ||
    rect.width <= 0 ||
    rect.height <= 0
  ) {
    return null;
  }
  return {
    x: Math.min(1, Math.max(0, (clientX - rect.left) / rect.width)),
    y: Math.min(1, Math.max(0, (clientY - rect.top) / rect.height)),
  };
};

export const getCaptchaErrorStatus = (error: unknown): number | undefined => {
  if (typeof error !== 'object' || error === null || !('status' in error)) {
    return undefined;
  }
  const status = (error as { status?: unknown }).status;
  return typeof status === 'number' ? status : undefined;
};

export const getCaptchaErrorMessage = (error: unknown, fallback: string): string => {
  if (error instanceof Error && error.message.trim() !== '') {
    return error.message;
  }
  return fallback;
};

export const subscribeToCaptchaEvents = (
  socket: Socket,
  onChallenge: CaptchaChallengeHandler,
  onClosed: CaptchaClosedHandler,
): (() => void) => {
  socket.on('captcha_challenge', onChallenge);
  socket.on('captcha_closed', onClosed);
  return () => {
    socket.off('captcha_challenge', onChallenge);
    socket.off('captcha_closed', onClosed);
  };
};
