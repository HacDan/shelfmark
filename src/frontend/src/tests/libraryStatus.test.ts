import { describe, it, expect } from 'vitest';

import type { LibraryProviderStatus } from '../types';
import {
  countLibraryFilters,
  describeLibraryProvider,
  formatLibraryAge,
  matchesLibraryFilter,
  missingLibraryFormats,
  readyLibraryFormats,
} from '../utils/libraryStatus';

const provider = (overrides: Partial<LibraryProviderStatus> = {}): LibraryProviderStatus => ({
  name: 'calibre',
  display_name: 'Calibre',
  content_types: ['ebook'],
  state: 'ready',
  item_count: 412,
  age_seconds: 120,
  message: null,
  ...overrides,
});

describe('readyLibraryFormats', () => {
  it('returns no formats when the library check is off', () => {
    expect(readyLibraryFormats(undefined)).toEqual([]);
    expect(readyLibraryFormats(null)).toEqual([]);
    expect(readyLibraryFormats([])).toEqual([]);
  });

  it('only trusts a format when every enabled provider for it is ready', () => {
    expect(readyLibraryFormats([provider()])).toEqual(['ebook']);
    expect(readyLibraryFormats([provider({ state: 'stale' })])).toEqual([]);
    expect(readyLibraryFormats([provider({ state: 'unavailable' })])).toEqual([]);
    expect(
      readyLibraryFormats([
        provider({ name: 'calibre', state: 'ready' }),
        provider({ name: 'calibre_second', display_name: 'Second Calibre', state: 'stale' }),
      ]),
    ).toEqual([]);
    expect(
      readyLibraryFormats([
        provider({
          name: 'audiobooks',
          display_name: 'Audiobookshelf',
          content_types: ['audiobook'],
        }),
        provider({ name: 'calibre', state: 'stale' }),
      ]),
    ).toEqual(['audiobook']);
  });
});

describe('missingLibraryFormats', () => {
  it('reports an explicit miss only for a format with a healthy check', () => {
    expect(missingLibraryFormats({ ebook: null }, ['ebook'])).toEqual(['ebook']);
    expect(missingLibraryFormats({ ebook: null }, [])).toEqual([]);
    expect(missingLibraryFormats({ ebook: null }, undefined)).toEqual([]);
    expect(missingLibraryFormats({ ebook: null }, ['audiobook'])).toEqual([]);
    expect(missingLibraryFormats(undefined, ['ebook'])).toEqual([]);
    expect(missingLibraryFormats({}, ['ebook'])).toEqual([]);
  });

  it('never reports owned, collection, or mixed formats as wholly missing', () => {
    expect(missingLibraryFormats({ ebook: 'owned' }, ['ebook'])).toEqual([]);
    expect(missingLibraryFormats({ ebook: 'collection' }, ['ebook'])).toEqual([]);
    expect(
      missingLibraryFormats({ ebook: 'owned', audiobook: null }, ['ebook', 'audiobook']),
    ).toEqual(['audiobook']);
  });

  it('returns misses in display order', () => {
    expect(missingLibraryFormats({ ebook: null, audiobook: null }, ['audiobook', 'ebook'])).toEqual(
      ['ebook', 'audiobook'],
    );
  });
});

describe('library filters', () => {
  it('counts loaded results without double-counting mixed or unlabelled books', () => {
    const books = [
      { library: { ebook: 'owned' as const } },
      { library: { ebook: null } },
      { library: { ebook: 'collection' as const, audiobook: null } },
      { library: undefined },
    ];

    expect(countLibraryFilters(books, ['ebook', 'audiobook'])).toEqual({
      all: 4,
      owned: 2,
      missing: 1,
    });
  });

  it('keeps In library and Not in library mutually exclusive', () => {
    const owned = { ebook: 'owned' as const };
    const missing = { ebook: null };
    const mixed = { ebook: 'collection' as const, audiobook: null };
    const unknown = undefined;
    const ready = ['ebook', 'audiobook'] as const;

    expect(matchesLibraryFilter(owned, 'owned', ready)).toBe(true);
    expect(matchesLibraryFilter(owned, 'missing', ready)).toBe(false);
    expect(matchesLibraryFilter(missing, 'owned', ready)).toBe(false);
    expect(matchesLibraryFilter(missing, 'missing', ready)).toBe(true);
    expect(matchesLibraryFilter(mixed, 'owned', ready)).toBe(true);
    expect(matchesLibraryFilter(mixed, 'missing', ready)).toBe(false);
    expect(matchesLibraryFilter(unknown, 'owned', ready)).toBe(false);
    expect(matchesLibraryFilter(unknown, 'missing', ready)).toBe(false);
    expect(matchesLibraryFilter(unknown, 'all', ready)).toBe(true);
  });

  it('does not claim a miss when the format was not checked', () => {
    expect(matchesLibraryFilter({ ebook: null }, 'missing', [])).toBe(false);
    expect(matchesLibraryFilter({ audiobook: null }, 'missing', ['ebook'])).toBe(false);
  });
});

describe('formatLibraryAge', () => {
  it('formats a missing age and short ages plainly', () => {
    expect(formatLibraryAge(null)).toBe('not synced yet');
    expect(formatLibraryAge(undefined)).toBe('not synced yet');
    expect(formatLibraryAge(Number.NaN)).toBe('not synced yet');
    expect(formatLibraryAge(-1)).toBe('not synced yet');
    expect(formatLibraryAge(0)).toBe('updated just now');
    expect(formatLibraryAge(59)).toBe('updated just now');
  });

  it('formats minutes, hours, and days', () => {
    expect(formatLibraryAge(60)).toBe('updated 1 min ago');
    expect(formatLibraryAge(3600)).toBe('updated 1 h ago');
    expect(formatLibraryAge(2 * 86400)).toBe('updated 2 d ago');
  });
});

describe('describeLibraryProvider', () => {
  it('gives a ready library its item count and age', () => {
    expect(describeLibraryProvider(provider())).toMatchObject({
      tone: 'ready',
      text: 'Calibre: 412 books · updated 2 min ago',
      detail: null,
    });
    expect(
      describeLibraryProvider(
        provider({
          name: 'audiobooks',
          display_name: 'Audiobookshelf',
          content_types: ['audiobook'],
          item_count: 1,
          age_seconds: 0,
        }),
      ),
    ).toMatchObject({
      tone: 'ready',
      text: 'Audiobookshelf: 1 audiobook · updated just now',
    });
  });

  it('warns when a stale library is shown from saved data', () => {
    const result = describeLibraryProvider(
      provider({ state: 'stale', item_count: 3, age_seconds: 7200, message: 'disk error' }),
    );

    expect(result.tone).toBe('warning');
    expect(result.text).toBe(
      'Calibre: refresh failed — showing the last saved list (3 books, updated 2 h ago)',
    );
    expect(result.detail).toBe('disk error');
  });

  it('warns and withholds ownership when a library cannot be read', () => {
    const result = describeLibraryProvider(
      provider({
        state: 'unavailable',
        item_count: null,
        age_seconds: null,
        message: 'mount gone',
      }),
    );

    expect(result.tone).toBe('warning');
    expect(result.text).toBe('Calibre library could not be read. Ownership is not shown.');
    expect(result.detail).toBe('mount gone');
  });
});
