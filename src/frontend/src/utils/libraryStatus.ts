import type { Book, LibraryFormat, LibraryOwnership, LibraryProviderStatus } from '../types';

export type LibraryFilter = 'all' | 'owned' | 'missing';

export interface LibraryProviderDescription {
  tone: 'ready' | 'warning';
  text: string;
  detail: string | null;
}

const FORMAT_ORDER: readonly LibraryFormat[] = ['ebook', 'audiobook'];

/** Formats the library check reports as owned, in display order. */
export function ownedLibraryFormats(library?: LibraryOwnership | null): LibraryFormat[] {
  if (!library) return [];
  return FORMAT_ORDER.filter(
    (format) => library[format] === 'owned' || library[format] === 'collection',
  );
}

/**
 * Formats with a healthy check that found nothing for this book.
 *
 * Only explicit nulls count: undefined means the payload held no answer for that
 * format, and no badge should claim the book is missing.
 */
export function missingLibraryFormats(
  library: LibraryOwnership | null | undefined,
  checkedFormats?: readonly LibraryFormat[] | null,
): LibraryFormat[] {
  if (!library || !checkedFormats || checkedFormats.length === 0) return [];
  const checked = new Set(checkedFormats);
  return FORMAT_ORDER.filter((format) => checked.has(format) && library[format] === null);
}

/**
 * Formats with a healthy check: at least one enabled provider covers the format,
 * and every enabled provider for that format answered cleanly.
 */
export function readyLibraryFormats(
  status?: readonly LibraryProviderStatus[] | null,
): LibraryFormat[] {
  if (!status || status.length === 0) return [];
  return FORMAT_ORDER.filter((format) => {
    const providers = status.filter((provider) => provider.content_types?.includes(format));
    return providers.length > 0 && providers.every((provider) => provider.state === 'ready');
  });
}

export function matchesLibraryFilter(
  library: LibraryOwnership | null | undefined,
  filter: LibraryFilter,
  readyFormats: readonly LibraryFormat[],
): boolean {
  if (filter === 'all') return true;
  const owned = ownedLibraryFormats(library);
  if (filter === 'owned') return owned.length > 0;
  return owned.length === 0 && missingLibraryFormats(library, readyFormats).length > 0;
}

export function countLibraryFilters(
  books: readonly Pick<Book, 'library'>[],
  readyFormats: readonly LibraryFormat[],
): Record<LibraryFilter, number> {
  const counts: Record<LibraryFilter, number> = { all: books.length, owned: 0, missing: 0 };
  for (const book of books) {
    if (matchesLibraryFilter(book.library, 'owned', readyFormats)) counts.owned += 1;
    if (matchesLibraryFilter(book.library, 'missing', readyFormats)) counts.missing += 1;
  }
  return counts;
}

export function formatLibraryAge(ageSeconds: number | null | undefined): string {
  if (ageSeconds == null || !Number.isFinite(ageSeconds) || ageSeconds < 0) {
    return 'not synced yet';
  }
  const seconds = Math.floor(ageSeconds);
  if (seconds < 60) return 'updated just now';
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `updated ${minutes} min ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 48) return `updated ${hours} h ago`;
  const days = Math.floor(hours / 24);
  return `updated ${days} d ago`;
}

function libraryItemCountLabel(provider: LibraryProviderStatus): string {
  const count = Math.max(0, provider.item_count ?? 0);
  const types = provider.content_types ?? [];
  let noun = 'item';
  if (types.length === 1 && types[0] === 'ebook') noun = 'book';
  if (types.length === 1 && types[0] === 'audiobook') noun = 'audiobook';
  return `${count} ${noun}${count === 1 ? '' : 's'}`;
}

/** Text and tone for one library in the results status line. */
export function describeLibraryProvider(
  provider: LibraryProviderStatus,
): LibraryProviderDescription {
  const detail = provider.message?.trim() || null;
  const countAndAge = `${libraryItemCountLabel(provider)}, ${formatLibraryAge(provider.age_seconds)}`;

  if (provider.state === 'ready') {
    return {
      tone: 'ready',
      text: `${provider.display_name}: ${libraryItemCountLabel(provider)} · ${formatLibraryAge(provider.age_seconds)}`,
      detail,
    };
  }
  if (provider.state === 'stale') {
    return {
      tone: 'warning',
      text: `${provider.display_name}: refresh failed — showing the last saved list (${countAndAge})`,
      detail,
    };
  }
  return {
    tone: 'warning',
    text: `${provider.display_name} library could not be read. Ownership is not shown.`,
    detail,
  };
}
