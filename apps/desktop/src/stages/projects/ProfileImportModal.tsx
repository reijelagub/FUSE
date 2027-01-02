import React, { useMemo, useRef, useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import {
  Alert,
  Badge,
  Button,
  Checkbox,
  Group,
  Modal,
  Stack,
  Text,
  Textarea,
} from '@mantine/core';
import { AlertTriangle, CheckCircle2, FileUp, Upload } from 'lucide-react';
import { unwrap } from '@/api/client';
import { importProjectProfileApiV1ProjectsProfileImportPost } from '@/api/generated/endpoints';
import type { ProjectProfileImportRequestProfile } from '@/api/generated/model';
import { queryKeys } from '@/api/queryKeys';
import { useEngine } from '@/context/EngineContext';
import { showToast } from '@/lib/toast';

export interface ProfileImportModalProps {
  opened: boolean;
  onClose: () => void;
}

interface ParsedSummary {
  profile: ProjectProfileImportRequestProfile;
  macrosCount: number;
  blockingCount: number;
  comparisonsCount: number;
  librariesCount: number;
  semanticCount: number;
  hasAny: boolean;
}

function summarizeProfileJson(raw: string): { summary: ParsedSummary | null; parseError: string | null } {
  const trimmed = raw.trim();
  if (!trimmed) return { summary: null, parseError: null };
  try {
    const parsed: unknown = JSON.parse(trimmed);
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      return { summary: null, parseError: 'Profile JSON root must be a JSON object.' };
    }
    const obj = parsed as Record<string, unknown>;
    const splink =
      obj.splink_settings && typeof obj.splink_settings === 'object' && !Array.isArray(obj.splink_settings)
        ? (obj.splink_settings as Record<string, unknown>)
        : {};
    const macros = Array.isArray(obj.macros) ? obj.macros : Array.isArray(obj.macros_config) ? obj.macros_config : null;
    const blocking = Array.isArray(obj.blocking)
      ? obj.blocking
      : Array.isArray(splink.blocking_rules_to_generate_predictions)
        ? splink.blocking_rules_to_generate_predictions
        : null;
    const comparisons = Array.isArray(obj.comparisons)
      ? obj.comparisons
      : Array.isArray(splink.comparisons)
        ? splink.comparisons
        : null;
    const libraries = Array.isArray(obj.libraries)
      ? obj.libraries
      : Array.isArray(obj.libraries_snapshot)
        ? obj.libraries_snapshot
        : null;
    const semantic =
      obj.semantic_types && typeof obj.semantic_types === 'object' && !Array.isArray(obj.semantic_types)
        ? Object.keys(obj.semantic_types).length
        : 0;
    const macrosCount = macros?.length ?? 0;
    const blockingCount = blocking?.length ?? 0;
    const comparisonsCount = comparisons?.length ?? 0;
    const librariesCount = libraries?.length ?? 0;
    const hasAny = macros !== null || blocking !== null || comparisons !== null || libraries !== null || semantic > 0;
    return {
      summary: {
        profile: obj,
        macrosCount,
        blockingCount,
        comparisonsCount,
        librariesCount,
        semanticCount: semantic,
        hasAny,
      },
      parseError: null,
    };
  } catch (err: unknown) {
    return {
      summary: null,
      parseError: err instanceof Error ? err.message : 'Invalid JSON syntax.',
    };
  }
}

export function ProfileImportModal({ opened, onClose }: ProfileImportModalProps): React.JSX.Element {
  const { client } = useEngine();
  const queryClient = useQueryClient();
  const fileInputRef = useRef<HTMLInputElement>(null);
  const [rawJson, setRawJson] = useState('');
  const [fileName, setFileName] = useState<string | null>(null);
  const [importMacros, setImportMacros] = useState(true);
  const [importBlocking, setImportBlocking] = useState(true);
  const [importComparisons, setImportComparisons] = useState(true);
  const [importLibraries, setImportLibraries] = useState(true);
  const [importSemanticTypes, setImportSemanticTypes] = useState(true);
  const [isImporting, setIsImporting] = useState(false);

  const { summary, parseError } = useMemo(() => summarizeProfileJson(rawJson), [rawJson]);

  const handleClose = () => {
    setRawJson('');
    setFileName(null);
    onClose();
  };

  const handleFileChange = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (!file) return;
    setFileName(file.name);
    try {
      const text = await file.text();
      setRawJson(text);
    } catch {
      showToast.error('Could not read the selected JSON file.');
    } finally {
      e.target.value = '';
    }
  };

  const handleImport = async () => {
    if (!client || !summary) return;
    setIsImporting(true);
    try {
      const res = unwrap(
        await importProjectProfileApiV1ProjectsProfileImportPost(
          {
            profile: summary.profile,
            import_macros: importMacros,
            import_blocking: importBlocking,
            import_comparisons: importComparisons,
            import_libraries: importLibraries,
            import_semantic_types: importSemanticTypes,
          },
          { client },
        ),
      );
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: queryKeys.projects.config() }),
        queryClient.invalidateQueries({ queryKey: queryKeys.projects.status() }),
        queryClient.invalidateQueries({ queryKey: queryKeys.normalize.all }),
        queryClient.invalidateQueries({ queryKey: queryKeys.blocking.all }),
        queryClient.invalidateQueries({ queryKey: queryKeys.comparisons.all }),
        queryClient.invalidateQueries({ queryKey: queryKeys.profile.all }),
      ]);
      const counts = [
        `${String(res.macros_imported ?? 0)} macros`,
        `${String(res.blocking_rules_imported ?? 0)} blocking rules`,
        `${String(res.comparisons_imported ?? 0)} comparisons`,
      ].join(', ');
      if (res.missing_columns && res.missing_columns.length > 0) {
        showToast.warning(
          `Profile imported (${counts}). Missing columns in current sources: ${res.missing_columns.join(', ')}`,
        );
      } else {
        showToast.success(`Setup profile imported (${counts}).`);
      }
      handleClose();
    } catch (err: unknown) {
      showToast.problem('Failed to import setup profile', err);
    } finally {
      setIsImporting(false);
    }
  };

  const canSubmit = Boolean(client && summary?.hasAny && !parseError && !isImporting);

  return (
    <Modal
      opened={opened}
      onClose={handleClose}
      title="Import Setup Profile"
      size="lg"
      withinPortal={false}
      transitionProps={{ duration: 0 }}
      closeButtonProps={{ 'aria-label': 'Close import setup profile modal' }}
    >
      <Stack gap="sm">
        <Text size="xs" c="dimmed">
          Import normalization macros, blocking rules, comparisons, and synonym libraries from a FUSE model package or
          setup profile JSON file.
        </Text>

        <Group justify="space-between" align="center">
          <input
            ref={fileInputRef}
            type="file"
            accept=".json,application/json"
            className="hidden"
            data-testid="profile-import-file-input"
            onChange={(e) => void handleFileChange(e)}
          />
          <Button
            size="xs"
            variant="default"
            leftSection={<FileUp className="w-3.5 h-3.5" />}
            onClick={() => fileInputRef.current?.click()}
            data-testid="profile-import-choose-file-btn"
          >
            Choose JSON file...
          </Button>
          {fileName && (
            <Text size="xs" c="dimmed" className="font-mono">
              {fileName}
            </Text>
          )}
        </Group>

        <Textarea
          label="Profile or model-package JSON"
          placeholder='{"macros": [...], "blocking": [...], "comparisons": [...]}'
          minRows={6}
          maxRows={10}
          autosize
          value={rawJson}
          onChange={(e) => setRawJson(e.currentTarget.value)}
          data-testid="profile-import-json-input"
          styles={{ input: { fontFamily: 'var(--font-mono, monospace)', fontSize: 12 } }}
        />

        {parseError && (
          <Alert color="orange" role="alert" icon={<AlertTriangle size={16} aria-hidden="true" />}>
            <Text size="xs">{parseError}</Text>
          </Alert>
        )}

        {summary && !parseError && (
          <Alert
            color={summary.hasAny ? 'teal' : 'orange'}
            icon={
              summary.hasAny ? (
                <CheckCircle2 size={16} aria-hidden="true" />
              ) : (
                <AlertTriangle size={16} aria-hidden="true" />
              )
            }
          >
            {summary.hasAny ? (
              <Group gap="xs" wrap="wrap">
                <Badge size="xs" variant="light" color="teal">
                  {summary.macrosCount} macros
                </Badge>
                <Badge size="xs" variant="light" color="teal">
                  {summary.blockingCount} blocking rules
                </Badge>
                <Badge size="xs" variant="light" color="teal">
                  {summary.comparisonsCount} comparisons
                </Badge>
                <Badge size="xs" variant="light" color="gray">
                  {summary.librariesCount} libraries
                </Badge>
                {summary.semanticCount > 0 && (
                  <Badge size="xs" variant="light" color="gray">
                    {summary.semanticCount} semantic types
                  </Badge>
                )}
              </Group>
            ) : (
              <Text size="xs">No recognized setup sections (macros, blocking, comparisons, libraries) found.</Text>
            )}
          </Alert>
        )}

        <Group gap="md" wrap="wrap">
          <Checkbox
            size="xs"
            label="Normalization macros"
            checked={importMacros}
            onChange={(e) => setImportMacros(e.currentTarget.checked)}
          />
          <Checkbox
            size="xs"
            label="Blocking rules"
            checked={importBlocking}
            onChange={(e) => setImportBlocking(e.currentTarget.checked)}
          />
          <Checkbox
            size="xs"
            label="Comparisons"
            checked={importComparisons}
            onChange={(e) => setImportComparisons(e.currentTarget.checked)}
          />
          <Checkbox
            size="xs"
            label="Synonym libraries"
            checked={importLibraries}
            onChange={(e) => setImportLibraries(e.currentTarget.checked)}
          />
          <Checkbox
            size="xs"
            label="Semantic types"
            checked={importSemanticTypes}
            onChange={(e) => setImportSemanticTypes(e.currentTarget.checked)}
          />
        </Group>

        <Group justify="flex-end" gap="xs" mt="xs">
          <Button size="xs" variant="default" onClick={handleClose} disabled={isImporting}>
            Cancel
          </Button>
          <Button
            size="xs"
            color="teal"
            leftSection={<Upload className="w-3.5 h-3.5" />}
            loading={isImporting}
            disabled={!canSubmit}
            onClick={() => void handleImport()}
            data-testid="profile-import-submit-btn"
          >
            Import Profile
          </Button>
        </Group>
      </Stack>
    </Modal>
  );
}
