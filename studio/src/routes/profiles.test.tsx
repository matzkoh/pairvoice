/** @vitest-environment jsdom */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { RouterProvider, createMemoryHistory, createRouter } from '@tanstack/react-router'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import { apiGet, apiSend } from '@/lib/api'

import { Route as rootRoute } from './__root'
import { Route as profilesRoute } from './profiles'

vi.mock('@/lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/api')>()
  return { ...actual, apiGet: vi.fn(), apiSend: vi.fn() }
})

beforeEach(() => {
  vi.spyOn(HTMLMediaElement.prototype, 'pause').mockImplementation(() => {})
  vi.spyOn(HTMLMediaElement.prototype, 'load').mockImplementation(() => {})
  vi.stubGlobal(
    'URL',
    class extends URL {
      static override createObjectURL() {
        return 'blob:voice'
      }
      static override revokeObjectURL() {}
    },
  )
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  vi.clearAllMocks()
})

async function draw() {
  vi.mocked(apiGet).mockImplementation(async (path) => {
    if (path === '/profiles') return { items: [], active: null }
    if (path === '/health')
      return {
        llm: { state: 'loaded' },
        tts: { state: 'loaded', pdd_steps: 4, anchor_text: 'こんにちは。' },
        sref: { state: 'downloading' },
        mute: { active: false },
      }
    if (path === '/corpus/counts') return { unreviewed: 0 }
    throw new Error(path)
  })
  let next = 1
  vi.mocked(apiSend).mockImplementation(async () => ({
    relative_path: `generations/${next++}.wav`,
    duration: 3,
  }))
  const router = createRouter({
    routeTree: rootRoute.addChildren([profilesRoute]),
    history: createMemoryHistory({ initialEntries: ['/profiles?id=new'] }),
  })
  render(
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      <RouterProvider router={router} />
    </QueryClientProvider>,
  )
  fireEvent.click(await screen.findByRole('tab', { name: /声質ガチャ/ }))
  expect(await screen.findByText(/モデルをダウンロード中/)).toBeTruthy()
  fireEvent.click(await screen.findByRole('button', { name: '声を引く' }))
  await screen.findByRole('button', { name: '候補 #3 を保存' })
  expect(screen.queryByText(/モデルをダウンロード中/)).toBeNull()
}

it('再生待ちでも WAV を保存でき、次の音声が見つからないときは前の声を残さない', async () => {
  const play = vi.spyOn(HTMLMediaElement.prototype, 'play').mockReturnValue(new Promise(() => {}))
  const request = vi
    .fn<typeof fetch>()
    .mockResolvedValueOnce(new Response('wav'))
    .mockResolvedValueOnce(new Response('missing', { status: 404 }))
  vi.stubGlobal('fetch', request)
  await draw()
  expect(await screen.findByText('再生待ち…')).toBeTruthy()
  expect(screen.getByRole('link', { name: 'WAVを保存' }).getAttribute('href')).toBe('blob:voice')
  fireEvent.click(screen.getByRole('button', { name: '候補 #2 を再生' }))
  expect(await screen.findByText(/音声ファイルが見つかりません/)).toBeTruthy()
  expect(screen.queryByRole('link', { name: 'WAVを保存' })).toBeNull()
  expect(document.querySelector('audio')?.hasAttribute('src')).toBe(false)
  expect(play).toHaveBeenCalledTimes(1)
})

it('自動再生を拒否されても候補を残し、ボタンで同じ音声を再生できる', async () => {
  const play = vi
    .spyOn(HTMLMediaElement.prototype, 'play')
    .mockResolvedValue(undefined)
    .mockRejectedValueOnce(new DOMException('blocked', 'NotAllowedError'))
  const fetchAudio = vi.fn(async () => new Response(new Blob(['wav'], { type: 'audio/wav' })))
  vi.stubGlobal('fetch', fetchAudio)
  await draw()
  expect(await screen.findByText(/ブラウザが再生を許可しませんでした/)).toBeTruthy()
  expect(screen.getByRole('link', { name: 'WAVを保存' }).getAttribute('href')).toBe('blob:voice')
  expect(fetchAudio).toHaveBeenCalledWith('/api/audio?path=generations%2F1.wav', expect.anything())
  expect(fetchAudio.mock.calls).toHaveLength(1)
  fireEvent.click(screen.getByRole('button', { name: '候補 #1 を再生' }))
  await waitFor(() => expect(play).toHaveBeenCalledTimes(2))
  expect(fetchAudio.mock.calls).toHaveLength(1)
  expect(document.querySelector('audio')?.src).toBe('blob:voice')
  expect(screen.queryByText(/ブラウザが再生を許可しませんでした/)).toBeNull()
  fireEvent.playing(document.querySelector('audio')!)
  expect(await screen.findByText('再生中')).toBeTruthy()
})

it('あとで押した候補だけが鳴り、再生を止めて再開しても表示が追従する', async () => {
  const play = vi.spyOn(HTMLMediaElement.prototype, 'play').mockResolvedValue(undefined)
  const first = Promise.withResolvers<Response>()
  const request = vi
    .fn<typeof fetch>()
    .mockReturnValueOnce(first.promise)
    .mockResolvedValueOnce(new Response('wav'))
  vi.stubGlobal('fetch', request)
  await draw()
  expect(screen.getByText('読み込み中…')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: '候補 #2 を再生' }))
  await waitFor(() => expect(play).toHaveBeenCalledTimes(1))
  fireEvent.playing(document.querySelector('audio')!)
  expect(await screen.findByText('再生中')).toBeTruthy()
  expect(request.mock.calls[0]?.[1]?.signal?.aborted).toBe(true)
  await act(async () => first.resolve(new Response('遅れて届いた音声')))
  expect(play).toHaveBeenCalledTimes(1)
  const audio = document.querySelector('audio')!
  fireEvent.pause(audio)
  expect(screen.queryByText('再生中')).toBeNull()
  fireEvent.playing(audio)
  expect(screen.getByText('再生中')).toBeTruthy()
  fireEvent.ended(audio)
  expect(screen.queryByText('再生中')).toBeNull()
})
