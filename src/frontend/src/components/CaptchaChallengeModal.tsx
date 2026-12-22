import { useCallback, useEffect, useRef, useState, type MouseEvent } from 'react';
import { createPortal } from 'react-dom';

import { useSocket } from '../contexts/SocketContext';
import { useBodyScrollLock } from '../hooks/useBodyScrollLock';
import { useDialogFocus } from '../hooks/useDialogFocus';
import { useEscapeKey } from '../hooks/useEscapeKey';
import { cancelCaptchaChallenge, sendCaptchaClick } from '../services/api';
import type { CaptchaChallenge } from '../types';

// A click normally answers with a fresh screenshot in about a second. If no update
// arrives (for example the page navigated), release the picture after this long so
// the user can try again or cancel.
const CLICK_REPLY_TIMEOUT_MS = 4000;

const errorStatus = (error: unknown): number | undefined => {
  if (typeof error !== 'object' || error === null || !('status' in error)) {
    return undefined;
  }
  const status = (error as { status?: unknown }).status;
  return typeof status === 'number' ? status : undefined;
};

const errorMessage = (error: unknown, fallback: string): string => {
  if (error instanceof Error && error.message.trim() !== '') {
    return error.message;
  }
  return fallback;
};

export const CaptchaChallengeModal = () => {
  const { socket } = useSocket();
  const [challenges, setChallenges] = useState<CaptchaChallenge[]>([]);
  const [sending, setSending] = useState(false);
  const [cancelling, setCancelling] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const busyTimerRef = useRef<number | null>(null);
  const pendingChallengeIdRef = useRef<string | null>(null);

  const active = challenges[0] ?? null;
  const activeId = active?.id ?? null;

  const clearPendingClick = useCallback(() => {
    if (busyTimerRef.current !== null) {
      window.clearTimeout(busyTimerRef.current);
      busyTimerRef.current = null;
    }
    pendingChallengeIdRef.current = null;
    setSending(false);
  }, []);

  useEffect(() => {
    if (!socket) {
      return undefined;
    }

    const handleChallenge = (challenge: CaptchaChallenge) => {
      if (!challenge || typeof challenge.id !== 'string') {
        return;
      }
      setChallenges((previous) => {
        const index = previous.findIndex((item) => item.id === challenge.id);
        if (index === -1) {
          return [...previous, challenge];
        }
        const existing = previous[index];
        if (existing.revision === challenge.revision && existing.image === challenge.image) {
          return previous;
        }
        const next = [...previous];
        next[index] = { ...existing, ...challenge };
        return next;
      });
      if (pendingChallengeIdRef.current === challenge.id) {
        clearPendingClick();
      }
    };

    const handleClosed = (payload: { id?: string } | null | undefined) => {
      if (!payload || typeof payload.id !== 'string') {
        return;
      }
      setChallenges((previous) => previous.filter((item) => item.id !== payload.id));
    };

    socket.on('captcha_challenge', handleChallenge);
    socket.on('captcha_closed', handleClosed);
    return () => {
      socket.off('captcha_challenge', handleChallenge);
      socket.off('captcha_closed', handleClosed);
    };
  }, [socket, clearPendingClick]);

  useEffect(() => {
    clearPendingClick();
    setCancelling(false);
    setError(null);
    return clearPendingClick;
  }, [activeId, clearPendingClick]);

  useBodyScrollLock(active !== null);

  const handleCancel = useCallback(async () => {
    if (!active || cancelling) {
      return;
    }
    const challengeId = active.id;
    setCancelling(true);
    setError(null);
    try {
      await cancelCaptchaChallenge(challengeId);
      setChallenges((previous) => previous.filter((item) => item.id !== challengeId));
    } catch (caught) {
      if (errorStatus(caught) === 404) {
        setChallenges((previous) => previous.filter((item) => item.id !== challengeId));
        return;
      }
      setError(errorMessage(caught, 'Could not cancel the check. Try again.'));
      setCancelling(false);
    }
  }, [active, cancelling]);

  useEscapeKey(active !== null, () => {
    void handleCancel();
  });

  const dialogFocus = useDialogFocus();

  const handleImageClick = async (event: MouseEvent<HTMLImageElement>) => {
    if (!active || sending || cancelling) {
      return;
    }
    const rect = event.currentTarget.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) {
      return;
    }
    const x = Math.min(1, Math.max(0, (event.clientX - rect.left) / rect.width));
    const y = Math.min(1, Math.max(0, (event.clientY - rect.top) / rect.height));
    const challengeId = active.id;
    setSending(true);
    setError(null);
    pendingChallengeIdRef.current = challengeId;
    if (busyTimerRef.current !== null) {
      window.clearTimeout(busyTimerRef.current);
    }
    busyTimerRef.current = window.setTimeout(() => {
      busyTimerRef.current = null;
      pendingChallengeIdRef.current = null;
      setSending(false);
    }, CLICK_REPLY_TIMEOUT_MS);

    try {
      await sendCaptchaClick(challengeId, x, y);
    } catch (caught) {
      clearPendingClick();
      if (errorStatus(caught) === 404) {
        setChallenges((previous) => previous.filter((item) => item.id !== challengeId));
        return;
      }
      setError(errorMessage(caught, 'Could not send the click. Try again.'));
    }
  };

  if (!active) {
    return null;
  }

  const host = active.host.trim() || 'the site';
  const titleId = 'captcha-challenge-modal-title';

  const modal = (
    // Above every other dialog and the toast stack, including the release modal that
    // triggered it.
    <div className="fixed inset-0 z-[1200] flex items-center justify-center p-4">
      <div className="absolute inset-0 bg-black/60" aria-hidden="true" />

      <div
        className="relative w-full max-w-md rounded-xl border border-(--border-muted) shadow-2xl"
        {...dialogFocus}
        style={{ background: 'var(--bg)' }}
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        data-testid="captcha-challenge-modal"
      >
        <header className="flex items-center justify-between border-b border-(--border-muted) px-5 py-4">
          <h3 id={titleId} className="text-lg font-semibold">
            Security check
          </h3>
          <button
            type="button"
            onClick={() => {
              void handleCancel();
            }}
            className="rounded-lg p-1.5 transition-colors hover:bg-(--hover-surface) disabled:cursor-not-allowed disabled:opacity-50"
            aria-label="Cancel security check"
            disabled={cancelling}
          >
            <svg
              className="h-5 w-5"
              fill="none"
              stroke="currentColor"
              viewBox="0 0 24 24"
              strokeWidth={1.5}
            >
              <path strokeLinecap="round" strokeLinejoin="round" d="M6 18L18 6M6 6l12 12" />
            </svg>
          </button>
        </header>

        <div className="space-y-3 px-5 py-4">
          <p className="text-sm opacity-90">
            Complete this image check for <span className="font-medium">{host}</span> to continue.
          </p>
          <p className="text-xs opacity-75">
            Click each matching tile, then click Verify. The picture updates after every click.
          </p>

          <div className="flex justify-center">
            <img
              src={active.image}
              alt={`Security check for ${host}. Click the matching tiles, then click Verify.`}
              className={`block h-auto w-full max-w-[400px] touch-manipulation rounded-lg border border-(--border-muted) select-none ${
                sending || cancelling ? 'cursor-wait opacity-90' : 'cursor-pointer'
              }`}
              draggable={false}
              onClick={(event) => {
                void handleImageClick(event);
              }}
              onContextMenu={(event) => {
                event.preventDefault();
              }}
            />
          </div>

          {error && (
            <p className="text-sm text-red-500" role="alert">
              {error}
            </p>
          )}
        </div>

        <footer className="flex items-center justify-between gap-3 border-t border-(--border-muted) px-5 py-3">
          <span className="text-xs opacity-70" aria-live="polite">
            {cancelling ? 'Cancelling...' : sending ? 'Sending click...' : ''}
          </span>
          <button
            type="button"
            onClick={() => {
              void handleCancel();
            }}
            className="rounded-lg border border-(--border-muted) px-4 py-2 text-sm transition-colors hover:bg-(--hover-surface) disabled:cursor-not-allowed disabled:opacity-50"
            disabled={cancelling}
          >
            Cancel
          </button>
        </footer>
      </div>
    </div>
  );

  return createPortal(modal, document.body);
};
