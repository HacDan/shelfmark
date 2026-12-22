import type { LibraryProviderStatus } from '../../types';
import { describeLibraryProvider } from '../../utils/libraryStatus';

interface LibraryStatusLineProps {
  status?: readonly LibraryProviderStatus[] | null;
}

/** Per-library check status under the results header; warnings when a check is not healthy. */
export function LibraryStatusLine({ status }: LibraryStatusLineProps) {
  if (!status || status.length === 0) return null;

  return (
    <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs">
      {status.map((provider) => {
        const description = describeLibraryProvider(provider);
        const isWarning = description.tone === 'warning';
        return (
          <span
            key={provider.name}
            className={`inline-flex items-center gap-1 ${
              isWarning
                ? 'font-medium text-amber-700 dark:text-amber-300'
                : 'text-gray-500 dark:text-gray-400'
            }`}
            title={description.detail ?? undefined}
          >
            {isWarning && (
              <svg
                className="h-3.5 w-3.5 shrink-0"
                fill="none"
                stroke="currentColor"
                viewBox="0 0 24 24"
                aria-hidden="true"
              >
                <path
                  strokeLinecap="round"
                  strokeLinejoin="round"
                  strokeWidth={2}
                  d="M12 9v4m0 4h.01M10.29 3.86 1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0Z"
                />
              </svg>
            )}
            <span>{description.text}</span>
          </span>
        );
      })}
    </div>
  );
}
