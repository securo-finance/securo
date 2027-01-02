import { useCallback, useEffect, useRef, useState } from 'react'

export type VoiceRecorderState = 'idle' | 'recording' | 'transcribing'

/** Why a recording could not start or finish. The caller maps it to copy. */
export type VoiceRecorderError = 'denied' | 'no-device' | 'unsupported' | 'empty' | 'failed'

// Opus in WebM (Chrome, Firefox, Edge), then MP4/AAC (Safari), then Ogg.
const MIME_CANDIDATES = ['audio/webm;codecs=opus', 'audio/webm', 'audio/mp4', 'audio/ogg;codecs=opus']

// A spoken chat message, not a dictation session: stop on our own after this
// so a forgotten recording does not run until the upload cap refuses it.
export const MAX_RECORDING_SECONDS = 120

export function isVoiceRecordingSupported(): boolean {
  return (
    typeof window !== 'undefined' &&
    typeof window.MediaRecorder !== 'undefined' &&
    !!navigator.mediaDevices?.getUserMedia
  )
}

function pickMimeType(): string | undefined {
  const isSupported = window.MediaRecorder?.isTypeSupported
  if (!isSupported) return undefined
  return MIME_CANDIDATES.find((type) => MediaRecorder.isTypeSupported(type))
}

function errorFromGetUserMedia(err: unknown): VoiceRecorderError {
  const name = (err as { name?: string } | null)?.name
  if (name === 'NotAllowedError' || name === 'SecurityError') return 'denied'
  if (name === 'NotFoundError' || name === 'OverconstrainedError') return 'no-device'
  return 'failed'
}

interface Options {
  /** Turns the finished clip into text (the API call). */
  transcribe: (audio: Blob) => Promise<string>
  onText: (text: string) => void
  onError: (error: VoiceRecorderError, cause?: unknown) => void
  maxSeconds?: number
}

/**
 * Records one clip from the microphone and hands it to `transcribe`.
 *
 * `start` asks for the microphone, `stop` ends the clip and transcribes it,
 * `cancel` throws it away. The microphone is released as soon as the clip
 * ends, and on unmount, so the browser's "recording" indicator never lingers.
 */
export function useVoiceRecorder({ transcribe, onText, onError, maxSeconds = MAX_RECORDING_SECONDS }: Options) {
  const [state, setState] = useState<VoiceRecorderState>('idle')
  const [elapsed, setElapsed] = useState(0)
  const recorderRef = useRef<MediaRecorder | null>(null)
  const streamRef = useRef<MediaStream | null>(null)
  const chunksRef = useRef<Blob[]>([])
  const discardRef = useRef(false)
  const timerRef = useRef<ReturnType<typeof setInterval> | null>(null)
  const mountedRef = useRef(true)
  // Set while the microphone permission is pending: `state` is still idle
  // then, and a second click would open a second stream nobody stops.
  const startingRef = useRef(false)

  // Latest callbacks without restarting anything when the parent re-renders.
  const callbacks = useRef({ transcribe, onText, onError })
  useEffect(() => {
    callbacks.current = { transcribe, onText, onError }
  })

  const release = useCallback(() => {
    if (timerRef.current) clearInterval(timerRef.current)
    timerRef.current = null
    streamRef.current?.getTracks().forEach((track) => track.stop())
    streamRef.current = null
  }, [])

  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
      discardRef.current = true
      if (recorderRef.current && recorderRef.current.state !== 'inactive') recorderRef.current.stop()
      release()
    }
  }, [release])

  const stop = useCallback(() => {
    const recorder = recorderRef.current
    if (recorder && recorder.state !== 'inactive') recorder.stop()
  }, [])

  const cancel = useCallback(() => {
    discardRef.current = true
    stop()
  }, [stop])

  const start = useCallback(async () => {
    if (state !== 'idle' || startingRef.current) return
    if (!isVoiceRecordingSupported()) {
      callbacks.current.onError('unsupported')
      return
    }
    let stream: MediaStream
    startingRef.current = true
    try {
      stream = await navigator.mediaDevices.getUserMedia({ audio: true })
    } catch (err) {
      callbacks.current.onError(errorFromGetUserMedia(err), err)
      return
    } finally {
      startingRef.current = false
    }
    if (!mountedRef.current) {
      stream.getTracks().forEach((track) => track.stop())
      return
    }

    const mimeType = pickMimeType()
    let recorder: MediaRecorder
    try {
      recorder = new MediaRecorder(stream, mimeType ? { mimeType } : undefined)
    } catch (err) {
      stream.getTracks().forEach((track) => track.stop())
      callbacks.current.onError('unsupported', err)
      return
    }

    streamRef.current = stream
    recorderRef.current = recorder
    chunksRef.current = []
    discardRef.current = false

    recorder.ondataavailable = (event) => {
      if (event.data.size > 0) chunksRef.current.push(event.data)
    }
    recorder.onstop = async () => {
      release()
      recorderRef.current = null
      const type = recorder.mimeType || mimeType || 'audio/webm'
      const clip = new Blob(chunksRef.current, { type })
      chunksRef.current = []
      if (discardRef.current || !mountedRef.current) {
        if (mountedRef.current) setState('idle')
        return
      }
      if (clip.size === 0) {
        setState('idle')
        callbacks.current.onError('empty')
        return
      }
      setState('transcribing')
      try {
        const text = await callbacks.current.transcribe(clip)
        if (!mountedRef.current) return
        if (text.trim()) callbacks.current.onText(text.trim())
        else callbacks.current.onError('empty')
      } catch (err) {
        if (mountedRef.current) callbacks.current.onError('failed', err)
      } finally {
        if (mountedRef.current) setState('idle')
      }
    }

    recorder.start()
    setElapsed(0)
    setState('recording')
    const startedAt = Date.now()
    timerRef.current = setInterval(() => {
      const seconds = Math.floor((Date.now() - startedAt) / 1000)
      setElapsed(seconds)
      if (seconds >= maxSeconds && recorder.state !== 'inactive') recorder.stop()
    }, 250)
  }, [state, maxSeconds, release])

  return { state, elapsed, start, stop, cancel }
}
