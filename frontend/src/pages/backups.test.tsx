import { act, screen, waitFor } from '@testing-library/react'
import { toast } from 'sonner'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import BackupPage from '@/pages/backups'
import { renderWithProviders, t } from '@/test/utils'
import type { BackupConfig, BackupItem, BackupPreview } from '@/lib/api'

const api = vi.hoisted(() => ({
  getConfig: vi.fn(),
  updateConfig: vi.fn(),
  list: vi.fn(),
  run: vi.fn(),
  download: vi.fn(),
  downloadStored: vi.fn(),
  previewUpload: vi.fn(),
  restoreUpload: vi.fn(),
  restoreStored: vi.fn(),
}))

vi.mock('@/lib/api', () => ({
  backup: api,
}))

const workspace = vi.hoisted(() => ({ canWrite: true }))

vi.mock('@/contexts/workspace-context', () => ({
  useWorkspace: () => ({
    current: { id: 'workspace-1' },
    canWrite: workspace.canWrite,
    refresh: vi.fn().mockResolvedValue(undefined),
  }),
}))

vi.mock('@/hooks/use-display-locale', () => ({
  useDateLocale: () => 'en-US',
}))

vi.mock('sonner', () => ({
  toast: { success: vi.fn(), error: vi.fn() },
}))

const config: BackupConfig = {
  scheduled_enabled: false,
  storage_shared: true,
  schedule: 'daily',
  content: 'both',
  retention_count: 10,
  retention_days: null,
  last_run_at: null,
  next_run_at: null,
}

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason?: unknown) => void
  const promise = new Promise<T>((resolvePromise, rejectPromise) => {
    resolve = resolvePromise
    reject = rejectPromise
  })
  return { promise, resolve, reject }
}

function preview(name: string): BackupPreview {
  return {
    valid: true,
    format_version: '1',
    export_date: '2026-10-24T12:00:00Z',
    workspace_id: 'workspace-1',
    workspace_name: name,
    content: 'both',
    entity_counts: { accounts: 1 },
    warnings: [],
  }
}

describe('BackupPage', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    workspace.canWrite = true
    api.getConfig.mockResolvedValue(config)
    api.list.mockResolvedValue([])
  })

  it('keeps Save disabled until the fetched configuration hydrates the form', async () => {
    const configRequest = deferred<BackupConfig>()
    api.getConfig.mockReturnValue(configRequest.promise)
    const { queryClient } = renderWithProviders(<BackupPage />)

    const save = screen.getByRole('button', { name: t('common.save') })
    const scheduleSwitch = screen.getByRole('switch', { name: t('backup.scheduleTitle') })
    expect(save).toBeDisabled()
    expect(scheduleSwitch).toBeDisabled()
    expect(queryClient.getQueryState(['backup-config', 'workspace-1'])).toBeDefined()
    expect(queryClient.getQueryState(['backups', 'workspace-1'])).toBeDefined()

    await act(async () => configRequest.resolve(config))
    await waitFor(() => expect(save).toBeEnabled())
    expect(scheduleSwitch).toBeEnabled()
  })

  it('shows a retryable error and disables scheduling when configuration loading fails', async () => {
    api.getConfig
      .mockRejectedValueOnce(new Error('network unavailable'))
      .mockResolvedValueOnce(config)
    const { user } = renderWithProviders(<BackupPage />)

    expect(await screen.findByText(t('backup.configLoadError'))).toBeInTheDocument()
    const scheduleSwitch = screen.getByRole('switch', { name: t('backup.scheduleTitle') })
    expect(scheduleSwitch).toBeDisabled()
    await user.click(screen.getByRole('button', { name: t('common.retry') }))
    await waitFor(() => expect(screen.queryByText(t('backup.configLoadError'))).not.toBeInTheDocument())
    await waitFor(() => expect(screen.getByRole('button', { name: t('common.save') })).toBeEnabled())
    expect(scheduleSwitch).toBeEnabled()
  })

  it('keeps unsaved edits when an identical config refetch completes', async () => {
    const { container, queryClient, user } = renderWithProviders(<BackupPage />)
    const save = await screen.findByRole('button', { name: t('common.save') })
    await waitFor(() => expect(save).toBeEnabled())
    const retentionCount = container.querySelector('input[type="number"]') as HTMLInputElement
    await user.clear(retentionCount)
    await user.type(retentionCount, '7')

    await act(async () => {
      await queryClient.invalidateQueries({ queryKey: ['backup-config'] })
    })

    await waitFor(() => expect(api.getConfig).toHaveBeenCalledTimes(2))
    expect(retentionCount).toHaveValue(7)
  })

  it('reads an encrypted upload again with its password and restores with it', async () => {
    api.previewUpload
      .mockRejectedValueOnce(new Error('This backup is encrypted: enter its password to restore it.'))
      .mockResolvedValueOnce(preview('Encrypted'))
    api.restoreUpload.mockResolvedValue({ workspace_id: 'w2', workspace_name: 'Encrypted (restored)' })
    const { container, user } = renderWithProviders(<BackupPage />)
    const input = container.querySelector('input[type="file"]') as HTMLInputElement
    const file = new File(['locked'], 'locked.zip', { type: 'application/zip' })

    await user.upload(input, file)
    await waitFor(() => expect(api.previewUpload).toHaveBeenCalledWith(file, undefined))
    const restoreButton = screen.getByRole('button', { name: t('backup.restore') })
    expect(restoreButton).toBeDisabled()

    await user.type(screen.getByLabelText(t('backup.passwordLabel')), 'secret phrase{Enter}')
    await waitFor(() => expect(api.previewUpload).toHaveBeenLastCalledWith(file, 'secret phrase'))
    await waitFor(() => expect(restoreButton).toBeEnabled())

    await user.click(restoreButton)
    await waitFor(() =>
      expect(api.restoreUpload).toHaveBeenCalledWith(file, expect.objectContaining({ password: 'secret phrase' })),
    )
  })

  it('ignores an older upload preview that resolves after the current file', async () => {
    const firstRequest = deferred<BackupPreview>()
    const secondRequest = deferred<BackupPreview>()
    api.previewUpload
      .mockReturnValueOnce(firstRequest.promise)
      .mockReturnValueOnce(secondRequest.promise)
    const { container, user } = renderWithProviders(<BackupPage />)
    const input = container.querySelector('input[type="file"]') as HTMLInputElement

    await user.upload(input, new File(['first'], 'first.zip', { type: 'application/zip' }))
    await user.upload(input, new File(['second'], 'second.zip', { type: 'application/zip' }))
    const restoreButton = screen.getByRole('button', { name: t('backup.restore') })
    expect(restoreButton).toBeDisabled()

    await act(async () => secondRequest.resolve(preview('Workspace B')))
    expect(await screen.findByText('Workspace B')).toBeInTheDocument()
    expect(restoreButton).toBeEnabled()

    await act(async () => firstRequest.resolve(preview('Workspace A')))
    expect(screen.getByText('Workspace B')).toBeInTheDocument()
    expect(screen.queryByText('Workspace A')).not.toBeInTheDocument()
  })

  it('keeps restore disabled when upload preview fails', async () => {
    api.previewUpload.mockRejectedValue(new Error('invalid backup'))
    const { container, user } = renderWithProviders(<BackupPage />)
    const input = container.querySelector('input[type="file"]') as HTMLInputElement

    await user.upload(input, new File(['invalid'], 'invalid.zip', { type: 'application/zip' }))

    const restoreButton = screen.getByRole('button', { name: t('backup.restore') })
    await waitFor(() => expect(api.previewUpload).toHaveBeenCalledTimes(1))
    await waitFor(() => expect(toast.error).toHaveBeenCalled())
    expect(restoreButton).toBeDisabled()
  })

  it('shows a retryable error instead of an empty list when loading stored backups fails', async () => {
    api.list.mockRejectedValue(new Error('network unavailable'))
    const { user } = renderWithProviders(<BackupPage />)

    expect(await screen.findByText(t('backup.listError'))).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: t('common.retry') }))
    await waitFor(() => expect(api.list).toHaveBeenCalledTimes(2))
  })

  it('shows a clean total for entity types omitted from the compact breakdown', async () => {
    const item: BackupItem = {
      id: 'backup-1',
      filename: 'backup.zip',
      size_bytes: 128,
      created_at: '2026-10-24T12:00:00Z',
      workspace_id: 'workspace-1',
      workspace_name: 'Workspace',
      content: 'both',
      entity_counts: { products: 2 },
    }
    api.list.mockResolvedValue([item])
    renderWithProviders(<BackupPage />)

    const summary = await screen.findByText(/Total: 2/)
    expect(summary).not.toHaveTextContent(t('backup.counts.empty'))
  })

  // A viewer, a suspended workspace and an account being closed all lose
  // write access: the server refuses runs, schedules and restores, so the
  // page keeps only the downloads and says why.
  it('keeps only the downloads when the workspace cannot be written', async () => {
    workspace.canWrite = false
    api.list.mockResolvedValue([storedBackup])
    renderWithProviders(<BackupPage />)

    await screen.findByText(storedBackup.filename)
    expect(screen.getByRole('status')).toHaveTextContent(t('backup.readOnlyNotice'))
    expect(screen.getByRole('button', { name: t('backup.downloadNow') })).toBeEnabled()
    expect(screen.getByRole('button', { name: t('backup.download') })).toBeEnabled()
    expect(screen.queryByRole('button', { name: t('backup.runNow') })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: t('backup.restore') })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: t('backup.chooseFile') })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: t('common.save') })).not.toBeInTheDocument()
    expect(screen.queryByRole('switch', { name: t('backup.scheduleTitle') })).not.toBeInTheDocument()
  })

  it('closes an open restore dialog when write access is lost', async () => {
    api.list.mockResolvedValue([storedBackup])
    const { rerender, user } = renderWithProviders(<BackupPage />)

    await screen.findByText(storedBackup.filename)
    // The upload panel has its own Restore; the stored backup's is the last one.
    await user.click(screen.getAllByRole('button', { name: t('backup.restore') }).at(-1)!)
    expect(await screen.findByRole('dialog')).toBeInTheDocument()

    workspace.canWrite = false
    rerender(<BackupPage />)

    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())

    // Write access coming back does not reopen the abandoned restore.
    workspace.canWrite = true
    rerender(<BackupPage />)
    await screen.findByRole('button', { name: t('backup.runNow') })
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(api.restoreStored).not.toHaveBeenCalled()
  })

  it('offers running, scheduling and restoring when the workspace can be written', async () => {
    api.list.mockResolvedValue([storedBackup])
    renderWithProviders(<BackupPage />)

    await screen.findByText(storedBackup.filename)
    expect(screen.queryByRole('status')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: t('backup.runNow') })).toBeInTheDocument()
    expect(screen.getAllByRole('button', { name: t('backup.restore') })).not.toHaveLength(0)
    expect(screen.getByRole('button', { name: t('common.save') })).toBeInTheDocument()
  })

  it('keeps skipped-pocket warnings visible after upload restore completes and clears selection', async () => {
    api.previewUpload.mockResolvedValue({
      ...preview('Config archive'),
      content: 'configuration',
      entity_counts: { goals: 2 },
    })
    api.restoreUpload.mockResolvedValue({
      workspace_id: 'w2',
      workspace_name: 'Config archive (restored)',
      mode: 'new_workspace',
      content: 'configuration',
      restored_counts: { goals: 0 },
      warnings: ['Skipped 2 pocket(s): a pocket is restored only together with its account.'],
    })
    const { container, user } = renderWithProviders(<BackupPage />)
    const input = container.querySelector('input[type="file"]') as HTMLInputElement

    await user.upload(input, new File(['zip'], 'config.zip', { type: 'application/zip' }))
    expect(await screen.findByText(t('backup.configurationPocketsNotice'))).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: t('backup.restore') }))

    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent(
      t('backup.restoreWarningsTitle', { name: 'Config archive (restored)' }),
    )
    expect(alert).toHaveTextContent(t('backup.skippedPocketsWarning', { count: 2 }))
    expect(toast.success).toHaveBeenCalledWith(
      t('backup.restoreSuccessWithWarnings', { name: 'Config archive (restored)' }),
    )
    expect(screen.getByText(t('backup.noFileSelected'))).toBeInTheDocument()

    const closeButton = screen.getByRole('button', { name: t('common.close') })
    expect(closeButton.className).toContain('size-11')
    expect(closeButton.className).toContain('sm:size-8')
    await user.click(closeButton)
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })

  it('localizes skipped-pocket warnings in the upload preview summary as well', async () => {
    api.previewUpload.mockResolvedValue({
      ...preview('Config archive'),
      content: 'configuration',
      warnings: ['Skipped 1 pocket(s): a pocket is restored only together with its account.'],
    })
    const { container, user } = renderWithProviders(<BackupPage />)
    const input = container.querySelector('input[type="file"]') as HTMLInputElement

    await user.upload(input, new File(['zip'], 'config.zip', { type: 'application/zip' }))

    expect(
      await screen.findByText(t('backup.skippedPocketsWarning', { count: 1 })),
    ).toBeInTheDocument()
  })

  it('keeps skipped-pocket warnings visible after stored-backup restore completes', async () => {
    const configBackup: BackupItem = {
      ...storedBackup,
      id: 'backup-config',
      filename: 'config-only.zip',
      content: 'configuration',
      entity_counts: { goals: 1 },
    }
    api.list.mockResolvedValue([configBackup])
    api.restoreStored.mockResolvedValue({
      workspace_id: 'w3',
      workspace_name: 'Workspace (restored)',
      mode: 'new_workspace',
      content: 'configuration',
      restored_counts: { goals: 0 },
      warnings: ['Skipped 1 pocket(s): a pocket is restored only together with its account.'],
    })
    const { user } = renderWithProviders(<BackupPage />)

    await screen.findByText('config-only.zip')
    await user.click(screen.getAllByRole('button', { name: t('backup.restore') }).at(-1)!)
    expect(await screen.findByRole('dialog')).toBeInTheDocument()
    expect(screen.getByText(t('backup.configurationPocketsNotice'))).toBeInTheDocument()

    const dialogButtons = screen.getAllByRole('button', { name: t('backup.restore') })
    await user.click(dialogButtons.at(-1)!)

    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent(
      t('backup.restoreWarningsTitle', { name: 'Workspace (restored)' }),
    )
    expect(alert).toHaveTextContent(t('backup.skippedPocketsWarning', { count: 1 }))
    expect(toast.success).toHaveBeenCalledWith(
      t('backup.restoreSuccessWithWarnings', { name: 'Workspace (restored)' }),
    )
  })

  it('warns before confirmation when restoring legacy accounts into the current workspace without pocket history', async () => {
    const legacyBackup: BackupItem = {
      ...storedBackup,
      id: 'backup-legacy',
      filename: 'legacy.zip',
      content: 'data',
      entity_counts: { accounts: 2 },
    }
    const pocketCapableBackup: BackupItem = {
      ...storedBackup,
      id: 'backup-v14',
      filename: 'v14.zip',
      content: 'both',
      entity_counts: { accounts: 2, goals: 1, goal_allocations: 2 },
    }
    api.list.mockResolvedValue([legacyBackup, pocketCapableBackup])
    api.restoreStored.mockResolvedValue({
      workspace_id: 'workspace-1',
      workspace_name: 'Workspace',
      mode: 'current_workspace',
      content: 'data',
      restored_counts: { accounts: 2 },
      warnings: [
        'Deleted 2 existing pocket(s) because this backup replaced accounts without pocket history.',
        'Skipped 3 pocket allocation(s): pocket allocations are restored only together with their accounts.',
      ],
    })
    const { user } = renderWithProviders(<BackupPage />)

    await screen.findByText('legacy.zip')
    // Open stored restore dialog for the legacy backup (first stored item).
    const restoreButtons = screen.getAllByRole('button', { name: t('backup.restore') })
    await user.click(restoreButtons[1]!)
    expect(await screen.findByRole('dialog')).toBeInTheDocument()
    // New workspace mode does not show the current-workspace pocket deletion notice.
    expect(screen.queryByText(t('backup.replaceAccountsDeletesPocketsNotice'))).not.toBeInTheDocument()

    // Switch restore mode inside dialog to current_workspace.
    const comboboxes = screen.getAllByRole('combobox')
    await user.click(comboboxes.at(-1)!)
    await user.click(await screen.findByRole('option', { name: t('backup.restoreMode.current_workspace') }))

    expect(screen.getByText(t('backup.replaceAccountsDeletesPocketsNotice'))).toBeInTheDocument()

    await user.type(screen.getByPlaceholderText('RESTORE'), 'RESTORE')
    const dialogRestore = screen.getAllByRole('button', { name: t('backup.restore') }).at(-1)!
    await user.click(dialogRestore)

    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent(t('backup.deletedPocketsWarning', { count: 2 }))
    expect(alert).toHaveTextContent(t('backup.skippedPocketAllocationsWarning', { count: 3 }))

    // A pocket-capable backup with goals + goal_allocations does not show the legacy deletion notice.
    await user.click(screen.getAllByRole('button', { name: t('backup.restore') }).at(-1)!)
    expect(await screen.findByRole('dialog')).toBeInTheDocument()
    const v14Comboboxes = screen.getAllByRole('combobox')
    await user.click(v14Comboboxes.at(-1)!)
    await user.click(await screen.findByRole('option', { name: t('backup.restoreMode.current_workspace') }))
    expect(screen.queryByText(t('backup.replaceAccountsDeletesPocketsNotice'))).not.toBeInTheDocument()
  })

  it('warns before upload confirmation when replacing accounts without pocket history even if metadata labels it configuration', async () => {
    api.previewUpload.mockResolvedValue({
      ...preview('Mislabeled upload'),
      content: 'configuration',
      entity_counts: { accounts: 2 },
      warnings: [],
    })
    const { container, user } = renderWithProviders(<BackupPage />)
    const input = container.querySelector('input[type="file"]') as HTMLInputElement

    await user.upload(input, new File(['zip'], 'legacy.zip', { type: 'application/zip' }))
    await screen.findByText('Mislabeled upload')

    // Switch upload content to data and restore mode to current_workspace.
    const comboboxes = screen.getAllByRole('combobox')
    await user.click(comboboxes[1]!)
    await user.click(await screen.findByRole('option', { name: t('backup.content.data') }))
    await user.click(comboboxes[2]!)
    await user.click(await screen.findByRole('option', { name: t('backup.restoreMode.current_workspace') }))

    expect(screen.getByText(t('backup.replaceAccountsDeletesPocketsNotice'))).toBeInTheDocument()
  })
})

const storedBackup: BackupItem = {
  id: 'backup-2',
  filename: 'stored.zip',
  size_bytes: 64,
  created_at: '2026-10-24T12:00:00Z',
  workspace_id: 'workspace-1',
  workspace_name: 'Workspace',
  content: 'both',
  entity_counts: { accounts: 1 },
}
