import type { LibraryFormat, LibraryOwnership } from '../../types';
import { missingLibraryFormats, ownedLibraryFormats } from '../../utils/libraryStatus';

export type OwnedFormat = LibraryFormat;

const LABELS: Record<OwnedFormat, string> = {
  ebook: 'Ebook already in your library',
  audiobook: 'Audiobook already in your library',
};

const COLLECTION_LABELS: Record<OwnedFormat, string> = {
  ebook: 'Ebook in your library, inside a collection',
  audiobook: 'Audiobook in your library, inside a collection',
};

const MISSING_LABELS: Record<OwnedFormat, string> = {
  ebook: 'Ebook not in your library',
  audiobook: 'Audiobook not in your library',
};

const SHORT: Record<OwnedFormat, string> = { ebook: 'Ebook', audiobook: 'Audiobook' };
const NO_CHECKED_FORMATS: readonly LibraryFormat[] = [];

/** Formats the library check reports as owned, in display order. */
export function ownedFormats(library?: LibraryOwnership | null): OwnedFormat[] {
  return ownedLibraryFormats(library);
}

/** Formats with a healthy check that found nothing for this book, in display order. */
export function missingFormats(
  library: LibraryOwnership | null | undefined,
  checkedFormats?: readonly OwnedFormat[] | null,
): OwnedFormat[] {
  return missingLibraryFormats(library, checkedFormats);
}

/** True when this format is only held inside a larger volume, not on its own. */
export function isCollectionHolding(
  library: LibraryOwnership | null | undefined,
  format: OwnedFormat,
): boolean {
  return library?.[format] === 'collection';
}

export function FormatIcon({ format, className }: { format: OwnedFormat; className: string }) {
  if (format === 'ebook') {
    return (
      <svg className={className} fill="none" stroke="currentColor" viewBox="0 0 24 24">
        <path
          strokeLinecap="round"
          strokeLinejoin="round"
          strokeWidth={2}
          d="M12 6.253v13m0-13C10.832 5.477 9.246 5 7.5 5S4.168 5.477 3 6.253v13C4.168 18.477 5.754 18 7.5 18s3.332.477 4.5 1.253m0-13C13.168 5.477 14.754 5 16.5 5c1.747 0 3.332.477 4.5 1.253v13C19.832 18.477 18.247 18 16.5 18c-1.746 0-3.332.477-4.5 1.253"
        />
      </svg>
    );
  }
  return (
    <svg className={className} fill="none" stroke="currentColor" viewBox="0 0 24 24">
      <path
        strokeLinecap="round"
        strokeLinejoin="round"
        strokeWidth={2}
        d="M4 14v-2a8 8 0 1116 0v2M4 14h3v6H4zm13 0h3v6h-3z"
      />
    </svg>
  );
}

interface LibraryBadgesProps {
  library?: LibraryOwnership | null;
  /** Formats with a healthy library check; a quiet missing badge shows for each explicit miss. */
  checkedFormats?: readonly LibraryFormat[];
  /** Solid pills for use over cover art; otherwise tinted inline pills. */
  overlay?: boolean;
  className?: string;
}

/** Owned and verified-missing library badges. Renders nothing when there is no verdict. */
export function LibraryBadges({
  library,
  checkedFormats = NO_CHECKED_FORMATS,
  overlay = false,
  className = '',
}: LibraryBadgesProps) {
  const owned = ownedFormats(library);
  const missing = missingFormats(library, checkedFormats);
  if (owned.length === 0 && missing.length === 0) return null;

  const pill = overlay
    ? 'rounded-md border border-sky-700 bg-sky-600 px-1.5 py-0.5 text-[10px] font-bold text-white'
    : 'rounded-md bg-sky-600/15 px-1.5 py-0.5 text-[10px] font-semibold text-sky-700 dark:text-sky-300';
  const missingPill = overlay
    ? 'rounded-md border border-neutral-500 bg-neutral-700/90 px-1.5 py-0.5 text-[10px] font-semibold text-white'
    : 'rounded-md bg-gray-500/10 px-1.5 py-0.5 text-[10px] font-semibold text-gray-600 dark:text-gray-300';
  const style = overlay
    ? { boxShadow: '0 2px 8px rgba(0, 0, 0, 0.4), 0 1px 3px rgba(0, 0, 0, 0.3)' }
    : undefined;

  return (
    <div className={`flex flex-wrap gap-1 ${className}`}>
      {owned.map((format) => (
        <span
          key={format}
          className={`flex items-center gap-0.5 ${pill}`}
          style={style}
          title={isCollectionHolding(library, format) ? COLLECTION_LABELS[format] : LABELS[format]}
          aria-label={
            isCollectionHolding(library, format) ? COLLECTION_LABELS[format] : LABELS[format]
          }
        >
          <FormatIcon format={format} className="h-3 w-3" />
          {isCollectionHolding(library, format) ? `${SHORT[format]} (in set)` : SHORT[format]}
        </span>
      ))}
      {missing.map((format) => (
        <span
          key={`missing-${format}`}
          className={`flex items-center gap-0.5 ${missingPill}`}
          style={style}
          title={MISSING_LABELS[format]}
          aria-label={MISSING_LABELS[format]}
        >
          <FormatIcon format={format} className="h-3 w-3" />
          Not in library
        </span>
      ))}
    </div>
  );
}
