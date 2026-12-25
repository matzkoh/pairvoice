import { useEffect, useRef, useState } from 'react'

import { ApiError, apiGetBlob, toErrorMessage } from '@/lib/api'
import { audioFilePath } from '@/lib/speak'

import type { ProfileStatus } from './queries'

export type Playback = ProfileStatus & { relativePath?: string; wav?: string }

function playbackError(err: unknown) {
  if (err instanceof DOMException && err.name === 'NotAllowedError') {
    return 'ブラウザが再生を許可しませんでした。再生ボタンを押すか、サイトの音声設定を確認してください。'
  }
  if (err instanceof ApiError && err.status === 404) {
    return '音声ファイルが見つかりません。もう一度生成してください。'
  }
  return `音声を再生できませんでした（${toErrorMessage(err)}）`
}

// 候補は WAV を取得してから鳴らす。自動再生が拒否されても、次に押したときは
// クリックの中ですぐ play できる。長い参照音声は従来どおりブラウザに直接読ませる。
export function useProfilePlayer() {
  const audioRef = useRef<HTMLAudioElement>(null)
  const pending = useRef<AbortController | null>(null)
  const cached = useRef<{ relativePath: string; wav: string } | null>(null)
  const [playback, setPlayback] = useState<Playback | null>(null)

  useEffect(
    () => () => {
      pending.current?.abort()
      if (cached.current) URL.revokeObjectURL(cached.current.wav)
      cached.current = null
    },
    [],
  )

  async function start(source: { url: string } | { relativePath: string }) {
    const player = audioRef.current
    if (!player) return
    pending.current?.abort()
    const request = new AbortController()
    pending.current = request
    player.pause()
    const relativePath = 'relativePath' in source ? source.relativePath : undefined
    if (cached.current && cached.current.relativePath !== relativePath) {
      URL.revokeObjectURL(cached.current.wav)
      cached.current = null
    }
    setPlayback(relativePath ? { relativePath, message: '読み込み中…', isError: false } : null)
    try {
      if ('url' in source) {
        player.src = source.url
      } else {
        if (!cached.current) {
          // 取得に失敗しても、ヘッダーの「続きを再生」で前の候補が鳴らないようにする。
          if (player.hasAttribute('src')) {
            player.removeAttribute('src')
            player.load()
          }
          const blob = await apiGetBlob(audioFilePath(source.relativePath), {
            allowNotFound: true,
            signal: request.signal,
          })
          if (request.signal.aborted) return
          cached.current = { relativePath: source.relativePath, wav: URL.createObjectURL(blob) }
        }
        player.src = cached.current.wav
        setPlayback({ ...cached.current, message: '再生待ち…', isError: false })
      }
      await player.play()
    } catch (err) {
      if (request.signal.aborted) return
      setPlayback({
        relativePath,
        message: playbackError(err),
        isError: true,
        wav: cached.current?.wav,
      })
    }
  }

  function onPlaying() {
    const voice = cached.current
    if (voice && audioRef.current?.getAttribute('src') === voice.wav) {
      setPlayback({ relativePath: voice.relativePath, message: '再生中', isError: false })
    }
  }

  function onPause() {
    const voice = cached.current
    if (!audioRef.current?.paused || !voice) return
    setPlayback((state) =>
      state && !state.isError && state.relativePath === voice.relativePath ? null : state,
    )
  }

  function onError() {
    const player = audioRef.current
    if (!player?.error) return
    setPlayback({ ...cached.current, message: '音声を再生できませんでした。', isError: true })
  }

  return {
    audioRef,
    playback,
    play: (url: string) => void start({ url }),
    playCandidate: (relativePath: string) => void start({ relativePath }),
    events: { onPause, onEnded: onPause, onPlaying, onError },
  }
}
