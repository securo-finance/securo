import { useState } from 'react'
import { useTranslation } from 'react-i18next'
import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import type { LlmConnection } from '@/lib/api'

interface Props {
  /** The provider being picked for voice input; null closes the dialog. */
  provider: LlmConnection | null
  /** The transcription model saved now, if any, to start from. */
  currentModel: string | null
  pending: boolean
  onConfirm: (model: string) => void
  onClose: () => void
}

/**
 * Asks for the transcription model before a provider takes over voice input.
 * A provider's default model is a chat model, and a self-hosted server rarely
 * has `whisper-1`, so the model is never guessed.
 */
export function VoiceProviderDialog({ provider, currentModel, pending, onConfirm, onClose }: Props) {
  const { t } = useTranslation()
  const [model, setModel] = useState('')
  const [openedFor, setOpenedFor] = useState<string | null>(null)
  if (provider && provider.id !== openedFor) {
    setOpenedFor(provider.id)
    setModel(currentModel || (provider.kind === 'openai' ? 'whisper-1' : ''))
  }
  const trimmed = model.trim()

  return (
    <Dialog open={!!provider} onOpenChange={(open) => { if (!open) { setOpenedFor(null); onClose() } }}>
      <DialogContent className="sm:max-w-md">
        <DialogHeader>
          <DialogTitle>{t('agents.voice.providers.dialogTitle', { name: provider?.name ?? '' })}</DialogTitle>
          <DialogDescription>{t('agents.voice.providers.dialogDescription')}</DialogDescription>
        </DialogHeader>
        <form
          className="space-y-2"
          onSubmit={(e) => {
            e.preventDefault()
            if (trimmed) onConfirm(trimmed)
          }}
        >
          <Label htmlFor="voice-provider-model">{t('agents.voice.settings.model')}</Label>
          <Input
            id="voice-provider-model"
            value={model}
            autoFocus
            maxLength={120}
            placeholder="Systran/faster-whisper-small"
            onChange={(e) => setModel(e.target.value)}
          />
          <p className="text-xs text-muted-foreground">{t('agents.voice.settings.modelHint')}</p>
          <DialogFooter className="pt-2">
            <Button type="button" variant="outline" onClick={() => { setOpenedFor(null); onClose() }}>
              {t('common.cancel')}
            </Button>
            <Button type="submit" disabled={!trimmed || pending}>
              {t('agents.voice.providers.confirm')}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  )
}
