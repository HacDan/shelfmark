import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type PointerEvent as ReactPointerEvent,
} from 'react';
import { createPortal } from 'react-dom';

import { useSocket } from '../contexts/SocketContext';
import { useBodyScrollLock } from '../hooks/useBodyScrollLock';
import { useDialogFocus } from '../hooks/useDialogFocus';
import { useEscapeKey } from '../hooks/useEscapeKey';
import { cancelCaptchaChallenge, sendCaptchaClick, sendCaptchaDrag } from '../services/api';
import type { CaptchaChallenge } from '../types';
import {
  getCaptchaErrorMessage,
  getCaptchaErrorStatus,
  isCaptchaDragGesture,
  normalizeCaptchaClick,
  normalizeCaptchaDrag,
  removeCaptchaChallenge,
  subscribeToCaptchaEvents,
  upsertCaptchaChallenge,
  type CaptchaClosedPayload,
} from './captchaChallengeModal.helpers';

// A click normally answers with a fresh screenshot in about a second. If no update
// arrives (for example the page navigated), release the picture after this long so
// the user can try again or cancel.
const CLICK_REPLY_TIMEOUT_MS = 4000;
// A drag takes longer through the helper relay and the next screenshot capture.
const DRAG_REPLY_TIMEOUT_MS = 8000;
// Movement below this many CSS pixels is a click on the image, not a drag.
const DRAG_THRESHOLD_PX = 6;

export const CaptchaChallengeModal = () => {
  const { socket } = useSocket();
  const [challenges, setChallenges] = useState<CaptchaChallenge[]>([]);
  const [sending, setSending] = useState(false);
  const [cancelling, setCancelling] = useState(false);
  const [dragging, setDragging] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const busyTimerRef = useRef<number | null>(null);
  const pendingChallengeIdRef = useRef<string | null>(null);
  const dragStartRef = useRef<{
    challengeId: string;
    pointerId: number;
    clientX: number;
    clientY: number;
  } | null>(null);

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

    const handleChallenge = (challenge: CaptchaChallenge | null | undefined) => {
      setChallenges((previous) => upsertCaptchaChallenge(previous, challenge));
      if (challenge && pendingChallengeIdRef.current === challenge.id) {
        clearPendingClick();
      }
    };

    const handleClosed = (payload: CaptchaClosedPayload | null | undefined) => {
      setChallenges((previous) => removeCaptchaChallenge(previous, payload));
    };

    return subscribeToCaptchaEvents(socket, handleChallenge, handleClosed);
  }, [socket, clearPendingClick]);

  useEffect(() => {
    clearPendingClick();
    setCancelling(false);
    setDragging(false);
    dragStartRef.current = null;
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
      if (getCaptchaErrorStatus(caught) === 404) {
        setChallenges((previous) => removeCaptchaChallenge(previous, { id: challengeId }));
        return;
      }
      setError(getCaptchaErrorMessage(caught, 'Could not cancel the check. Try again.'));
      setCancelling(false);
    }
  }, [active, cancelling]);

  useEscapeKey(active !== null, () => {
    void handleCancel();
  });

  const dialogFocus = useDialogFocus();

  const runCaptchaAction = useCallback(
    async (
      challengeId: string,
      action: () => Promise<void>,
      timeoutMs = CLICK_REPLY_TIMEOUT_MS,
    ) => {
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
      }, timeoutMs);

      try {
        await action();
      } catch (caught) {
        clearPendingClick();
        if (getCaptchaErrorStatus(caught) === 404) {
          setChallenges((previous) => removeCaptchaChallenge(previous, { id: challengeId }));
          return;
        }
        setError(getCaptchaErrorMessage(caught, 'Could not send the action. Try again.'));
      }
    },
    [clearPendingClick],
  );

  const handleImagePointerDown = (event: ReactPointerEvent<HTMLImageElement>) => {
    if (!active || sending || cancelling || event.button !== 0) {
      return;
    }
    dragStartRef.current = {
      challengeId: active.id,
      pointerId: event.pointerId,
      clientX: event.clientX,
      clientY: event.clientY,
    };
    if (typeof event.currentTarget.setPointerCapture === 'function') {
      event.currentTarget.setPointerCapture(event.pointerId);
    }
  };

  const handleImagePointerMove = (event: ReactPointerEvent<HTMLImageElement>) => {
    const start = dragStartRef.current;
    if (!start || start.pointerId !== event.pointerId || dragging) {
      return;
    }
    if (
      isCaptchaDragGesture(
        start.clientX,
        start.clientY,
        event.clientX,
        event.clientY,
        DRAG_THRESHOLD_PX,
      )
    ) {
      setDragging(true);
    }
  };

  const handleImagePointerCancel = (event: ReactPointerEvent<HTMLImageElement>) => {
    if (dragStartRef.current?.pointerId === event.pointerId) {
      dragStartRef.current = null;
      setDragging(false);
    }
  };

  const handleImagePointerUp = (event: ReactPointerEvent<HTMLImageElement>) => {
    const start = dragStartRef.current;
    if (!start || start.pointerId !== event.pointerId) {
      return;
    }
    dragStartRef.current = null;
    setDragging(false);
    if (!active || start.challengeId !== active.id || sending || cancelling) {
      return;
    }
    const rect = event.currentTarget.getBoundingClientRect();
    const challengeId = active.id;
    if (
      isCaptchaDragGesture(
        start.clientX,
        start.clientY,
        event.clientX,
        event.clientY,
        DRAG_THRESHOLD_PX,
      )
    ) {
      const drag = normalizeCaptchaDrag(
        start.clientX,
        start.clientY,
        event.clientX,
        event.clientY,
        rect,
      );
      if (!drag) {
        return;
      }
      void runCaptchaAction(
        challengeId,
        () => sendCaptchaDrag(challengeId, drag.start_x, drag.start_y, drag.end_x, drag.end_y),
        DRAG_REPLY_TIMEOUT_MS,
      );
      return;
    }
    const point = normalizeCaptchaClick(event.clientX, event.clientY, rect);
    if (!point) {
      return;
    }
    void runCaptchaAction(challengeId, () => sendCaptchaClick(challengeId, point.x, point.y));
  };

  if (!active) {
    return null;
  }

  const host = active.host.trim() || 'the site';
  const titleId = 'captcha-challenge-modal-title';
  let imageCursorClass = 'cursor-grab';
  if (dragging) {
    imageCursorClass = 'cursor-grabbing';
  } else if (sending || cancelling) {
    imageCursorClass = 'cursor-wait opacity-90';
  }
  let statusText = '';
  if (cancelling) {
    statusText = 'Cancelling...';
  } else if (sending) {
    statusText = 'Sending...';
  } else if (dragging) {
    statusText = 'Release to send the drag.';
  }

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
            Click matching tiles, or drag the piece to the matching spot. The picture updates after
            each action.
          </p>

          <div className="flex justify-center">
            <img
              src={active.image}
              alt={`Security check for ${host}. Click matching tiles or drag the piece to the matching spot.`}
              className={`block h-auto w-full max-w-[400px] touch-none rounded-lg border border-(--border-muted) select-none ${imageCursorClass}`}
              draggable={false}
              onPointerDown={handleImagePointerDown}
              onPointerMove={handleImagePointerMove}
              onPointerUp={handleImagePointerUp}
              onPointerCancel={handleImagePointerCancel}
              onLostPointerCapture={handleImagePointerCancel}
              onDragStart={(event) => {
                event.preventDefault();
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
            {statusText}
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
