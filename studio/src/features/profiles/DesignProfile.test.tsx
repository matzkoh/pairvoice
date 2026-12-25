/** @vitest-environment jsdom */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'

import { apiSend } from '@/lib/api'

import { DesignProfile } from './DesignProfile'

vi.mock('@/lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/api')>()
  return { ...actual, apiSend: vi.fn() }
})

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

function renderDesign(sref = false) {
  const onPlay = vi.fn()
  const onStatus = vi.fn()
  const onCreated = vi.fn()
  render(
    <QueryClientProvider client={new QueryClient()}>
      <DesignProfile
        sref={sref}
        initialCaption="やわらかい声。"
        anchorText="pairvoice が申告した文です。"
        pairvoiceDown={false}
        onPlay={onPlay}
        onStatus={onStatus}
        onCreated={onCreated}
      />
    </QueryClientProvider>,
  )
  return { onPlay, onStatus, onCreated }
}

async function draw() {
  await act(async () => {
    fireEvent.click(screen.getByRole('button', { name: '声を引く' }))
  })
}

it('声質ガチャは声の seed だけを変え、選んだ番号で保存する', async () => {
  vi.mocked(apiSend).mockImplementation(async (path: string) =>
    path === '/synthesize'
      ? { relative_path: 'generations/voice.wav', duration: 3 }
      : { id: 'p-sref', name: 'ガチャの声' },
  )
  const { onCreated } = renderDesign(true)
  await draw()
  const draws = vi.mocked(apiSend).mock.calls.map(([, , body]) => {
    if (!body || typeof body !== 'object' || !('sref_seed' in body))
      throw new Error('声のシードがない')
    return body
  })
  expect(draws).toHaveLength(3)
  for (const body of draws) {
    expect(Number.isInteger(body.sref_seed)).toBe(true)
    expect(body.sref_seed).toBeGreaterThanOrEqual(0)
    expect(body.sref_seed).toBeLessThanOrEqual(999999999)
    expect(body).not.toHaveProperty('sampler.rng_seed')
    expect(body).toMatchObject({ caption: '' })
  }
  const seed = screen.getByRole<HTMLInputElement>('textbox', { name: '声のシード' })
  fireEvent.click(screen.getAllByRole('button', { name: 'この番号を使う' })[1]!)
  expect(seed.value).toBe(String(draws[1]!.sref_seed))
  fireEvent.click(screen.getByRole('button', { name: 'ランダムに戻す' }))
  expect(seed.value).toBe('')
  fireEvent.change(seed, { target: { value: '1000000000' } })
  expect(screen.getByRole<HTMLButtonElement>('button', { name: '声を引く' }).disabled).toBe(true)
  fireEvent.change(seed, { target: { value: '0' } })
  fireEvent.change(screen.getByLabelText('候補に読ませる文'), { target: { value: '違う文。' } })
  await draw()
  expect(apiSend).toHaveBeenCalledTimes(4)
  expect(apiSend).toHaveBeenLastCalledWith(
    '/synthesize',
    'POST',
    expect.objectContaining({
      sref_seed: 0,
      text: '違う文。',
    }),
  )
  fireEvent.click(screen.getByRole('button', { name: '候補 #2 を保存' }))
  fireEvent.change(screen.getByLabelText('候補 #2 の名前'), { target: { value: 'ガチャの声' } })
  await act(async () => {
    fireEvent.click(screen.getByRole('button', { name: 'この声で作る' }))
  })
  expect(apiSend).toHaveBeenLastCalledWith('/profiles/sref', 'POST', {
    name: 'ガチャの声',
    sref_seed: draws[1]!.sref_seed,
  })
  expect(onCreated).toHaveBeenCalledWith('p-sref')
})

it('候補は参照音声を使わない design で作り、選んだ候補の音声からプロファイルを作る', async () => {
  vi.mocked(apiSend).mockImplementation(async (path: string) =>
    path === '/synthesize'
      ? { relative_path: 'generations/candidate.wav', duration: 9.5 }
      : { id: 'p-new', name: '作った声' },
  )
  const { onPlay, onStatus, onCreated } = renderDesign()

  fireEvent.change(screen.getByRole('slider'), { target: { value: '1' } })
  await act(async () => {
    fireEvent.click(screen.getByRole('button', { name: '候補を作る' }))
  })

  const [path, method, body] = vi.mocked(apiSend).mock.calls[0]!
  expect([path, method]).toEqual(['/synthesize', 'POST'])
  expect(body).toMatchObject({
    text: 'pairvoice が申告した文です。',
    caption: 'やわらかい声。',
    design: true,
  })
  // 最初に鳴らせるようになった候補はすぐ鳴らす
  expect(onPlay).toHaveBeenCalledWith('/api/audio?path=generations%2Fcandidate.wav')

  // 名前の欄は、保存すると決めてから開く
  expect(screen.queryByRole('textbox', { name: '候補 #1 の名前' })).toBeNull()
  fireEvent.click(screen.getByRole('button', { name: '候補 #1 を保存' }))
  fireEvent.change(screen.getByRole('textbox', { name: '候補 #1 の名前' }), {
    target: { value: '作った声' },
  })
  // 変換を確定する Enter では作らない
  fireEvent.keyDown(screen.getByRole('textbox', { name: '候補 #1 の名前' }), {
    key: 'Enter',
    isComposing: true,
  })
  expect(vi.mocked(apiSend).mock.calls.some(([p]) => p === '/profiles')).toBe(false)
  await act(async () => {
    fireEvent.click(screen.getByRole('button', { name: 'この声で作る' }))
  })

  // 選んだ候補の声を残す。別の文を読ませて参照音声にするのも、声の表現を残すのもサーバー
  expect(apiSend).toHaveBeenLastCalledWith('/profiles', 'POST', {
    name: '作った声',
    // 候補を作った caption はプロファイルに入れない
    caption: '',
    takes: ['generations/candidate.wav'],
    extend: true,
    rng_seed: expect.any(Number),
  })
  expect(onStatus).toHaveBeenCalledWith(expect.objectContaining({ isError: false }))
  expect(screen.getByText('保存済み')).toBeTruthy()
  // 作ったプロファイルを開く
  expect(onCreated).toHaveBeenCalledWith('p-new')
})
