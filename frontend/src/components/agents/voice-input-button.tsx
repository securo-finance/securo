import { useEffect } from 'react'
import { useTranslation } from 'react-i18next'
import { Loader2, Mic, Square, X } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { agents } from '@/lib/api'
import { extractApiError } from '@/lib/api-errors'
import {
  useVoiceRecorder,
  type VoiceRecorderError,
  type VoiceRecorderState,
} from '@/hooks/use-voice-recorder'

interface Props {
  /** The transcript, for the caller to put in the message box. */
  onText: (text: string) => void
  onError: (message: string) => void
  onStateChange?: (state: VoiceRecorderState) => void
  disabled?: boolean
}

function formatElapsed(seconds: number): string {
  const m = Math.floor(seconds / 60)
  const s = seconds % 60
  return `${m}:${s.toString().padStart(2, '0')}`
}

/**
 * Microphone button for the chat composer. Click to record, click again to
 * stop; the clip is transcribed and the text handed back through `onText`
 * so the person can read and edit it before sending.
 */
export function VoiceInputButton({ onText, onError, onStateChange, disabled }: Props) {
  const { t } = useTranslation()

  const errorText = (error: VoiceRecorderError, cause?: unknown): string => {
    switch (error) {
      case 'denied':
        return t('agents.voice.errors.denied')
      case 'no-device':
        return t('agents.voice.errors.noDevice')
      case 'unsupported':
        return t('agents.voice.errors.unsupported')
      case 'empty':
        return t('agents.voice.errors.empty')
      default:
        return cause ? extractApiError(cause, t('agents.voice.errors.failed')) : t('agents.voice.errors.failed')
    }
  }

  const { state, elapsed, start, stop, cancel } = useVoiceRecorder({
    // No language hint: the interface language says nothing about the one
    // spoken, and Whisper given the wrong one translates instead of transcribing.
    transcribe: async (clip) => (await agents.transcribe(clip)).text,
    onText,
    onError: (error, cause) => onError(errorText(error, cause)),
  })

  useEffect(() => {
    onStateChange?.(state)
  }, [state, onStateChange])

  if (state === 'recording') {
    return (
      <div className="flex shrink-0 items-center gap-1">
        <Button
          type="button"
          variant="ghost"
          size="icon-sm"
          onClick={cancel}
          aria-label={t('agents.voice.cancel')}
          title={t('agents.voice.cancel')}
        >
          <X className="h-4 w-4" />
        </Button>
        <Button
          type="button"
          variant="destructive"
          onClick={stop}
          aria-label={t('agents.voice.stop')}
          title={t('agents.voice.stop')}
          size="sm"
          className="h-8 gap-2 tabular-nums"
        >
          <span className="relative flex h-2 w-2">
            <span className="absolute inline-flex h-full w-full animate-ping rounded-full bg-white opacity-75" />
            <span className="relative inline-flex h-2 w-2 rounded-full bg-white" />
          </span>
          {formatElapsed(elapsed)}
          <Square className="h-3.5 w-3.5 fill-current" />
        </Button>
      </div>
    )
  }

  return (
    <Button
      type="button"
      variant="ghost"
      size="icon-sm"
      onClick={() => void start()}
      disabled={disabled || state === 'transcribing'}
      aria-label={state === 'transcribing' ? t('agents.voice.transcribing') : t('agents.voice.start')}
      title={state === 'transcribing' ? t('agents.voice.transcribing') : t('agents.voice.start')}
      className="shrink-0"
    >
      {state === 'transcribing' ? <Loader2 className="h-4 w-4 animate-spin" /> : <Mic className="h-4 w-4" />}
    </Button>
  )
}
