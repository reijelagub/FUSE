import { describe, expect, it, vi } from 'vitest';
import { fireEvent, screen, waitFor } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { server } from '@/test/setup';
import { renderWithProviders } from '@/test/utils';
import {
  MACRO_STEP_CATALOG,
  parseRawMacroStep,
  serializeStepForBackend,
} from '@/features/normalize/macroCatalog';
import { ProfileImportModal } from './ProfileImportModal';

describe('strip_company_suffixes macro catalog integration', () => {
  it('registers strip_company_suffixes and parses aliases cleanly', () => {
    const entry = MACRO_STEP_CATALOG.find((p) => p.stepType === 'strip_company_suffixes');
    expect(entry).toBeDefined();
    expect(entry?.label).toBe('Strip Corporate Suffixes');

    for (const alias of ['strip_company_suffixes', 'strip_corp_suffix', 'strip_legal_suffix', 'clean_company_suffixes']) {
      const parsed = parseRawMacroStep({ type: alias, enabled: true, params: {} }, 0);
      expect(parsed.stepType).toBe('strip_company_suffixes');
      expect(serializeStepForBackend(parsed).type).toBe('strip_company_suffixes');
    }
  });
});

describe('ProfileImportModal', () => {
  it('parses model-package JSON, previews counts, and posts to /api/v1/projects/profile/import', async () => {
    let postedBody: Record<string, unknown> | undefined;
    server.use(
      http.post('http://127.0.0.1:8001/api/v1/projects/profile/import', async ({ request }) => {
        postedBody = (await request.json()) as Record<string, unknown>;
        return HttpResponse.json({
          status: 'imported',
          macros_imported: 1,
          blocking_rules_imported: 1,
          comparisons_imported: 1,
          libraries_imported: 1,
          semantic_types_imported: 0,
          deterministic_rules_imported: 0,
          applied_sections: ['macros', 'blocking', 'comparisons', 'libraries'],
          missing_columns: [],
        });
      }),
    );

    const onClose = vi.fn();
    renderWithProviders(<ProfileImportModal opened onClose={onClose} />);

    const submitBtn = screen.getByTestId('profile-import-submit-btn');
    expect(submitBtn).toHaveProperty('disabled', true);

    const pkg = {
      macros_config: [
        { id: 'm1', name: 'Clean org', input_column: 'org', output_column: 'org', steps: [{ type: 'strip_company_suffixes' }] },
      ],
      splink_settings: {
        blocking_rules_to_generate_predictions: ['l."org" = r."org"'],
        comparisons: [
          {
            output_column_name: 'org',
            comparison_levels: [
              { sql_condition: '"org_l" IS NULL OR "org_r" IS NULL', is_null_level: true },
              { sql_condition: '"org_l" = "org_r"', label_for_charts: 'Exact' },
              { sql_condition: 'ELSE', label_for_charts: 'Else' },
            ],
          },
        ],
      },
      libraries_snapshot: [{ category: 'company_suffixes', term: 'inc', canonical: 'Incorporated', variants: ['inc.'] }],
    };

    fireEvent.change(screen.getByTestId('profile-import-json-input'), {
      target: { value: JSON.stringify(pkg) },
    });

    expect(screen.getByText('1 macros')).toBeInstanceOf(HTMLElement);
    expect(screen.getByText('1 blocking rules')).toBeInstanceOf(HTMLElement);
    expect(screen.getByText('1 comparisons')).toBeInstanceOf(HTMLElement);
    expect(screen.getByText('1 libraries')).toBeInstanceOf(HTMLElement);
    await waitFor(() => expect(submitBtn).toHaveProperty('disabled', false));

    fireEvent.click(submitBtn);

    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
    expect(postedBody).toBeDefined();
    expect(postedBody?.import_macros).toBe(true);
    expect(postedBody?.import_blocking).toBe(true);
    expect(postedBody?.import_comparisons).toBe(true);
  });

  it('shows parse error on invalid JSON and keeps import disabled', () => {
    renderWithProviders(<ProfileImportModal opened onClose={vi.fn()} />);

    fireEvent.change(screen.getByTestId('profile-import-json-input'), {
      target: { value: '{not valid json' },
    });

    expect(screen.getByRole('alert')).toBeInstanceOf(HTMLElement);
    expect(screen.getByTestId('profile-import-submit-btn')).toHaveProperty('disabled', true);
  });
});
