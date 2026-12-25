import { queryOptions } from '@tanstack/react-query'

import { apiSend } from '@/lib/api'
import type { ProfileItem } from '@/lib/api-types'
import { type MixSource, speakOnce } from '@/lib/speak'

import { seedsFor } from './useTakes'
import type { MixPart } from './voiceRegion'

// 2択では素材が澄んでいても、混ぜて読ませた音がこもることがある。
// 話者はそのままで読み方の種だけ変える。失敗が続いたら別の組に進めるようにする。
export const MIX_ATTEMPTS = 3

export function pickQueryOptions(
  text: string,
  caption: string,
  seed: number,
  mix: readonly MixPart[],
) {
  return queryOptions({
    queryKey: ['pick-mix', text, caption, seed, mix] as const,
    queryFn: async ({ signal }) => {
      for (let i = 0; i < MIX_ATTEMPTS; i++) {
        const used = i === 0 ? seed : seedsFor(null, 1)[0]!
        const take = await speakOnce(
          { text, caption, sampler: { rng_seed: used }, mix: [...mix] },
          signal,
        )
        if (!take.band_limited) return { relative_path: take.relative_path, seed: used }
      }
      throw new Error(`${MIX_ATTEMPTS} 回ともこもった音になりました。別の組か文を試してください`)
    },
    staleTime: Infinity,
    gcTime: Infinity,
    retry: false,
  })
}

// 合成した音声は (文, caption, seed, 混ぜ具合) で決まる。戻ったときに取り直さない
export function mixQueryOptions(
  text: string,
  caption: string,
  seed: number,
  mix: readonly MixSource[],
) {
  return queryOptions({
    queryKey: ['mix', text, caption, seed, mix] as const,
    queryFn: () => speakOnce({ text, caption, sampler: { rng_seed: seed }, mix: [...mix] }),
    staleTime: Infinity,
    gcTime: Infinity,
    retry: false,
  })
}

// 選んだテイクの声を残す。サーバーがその声で決まった文も読ませて参照音声にし、声の表現も保存する。
// 作った声の caption は空にする（声を作るための描写は、読み上げでは声を言い直すだけ。話し方を
// 足したければ後で書ける。createFromMix も同じ）
export function createFromTake(name: string, take: string, seed: number) {
  return apiSend<ProfileItem>('/profiles', 'POST', {
    name,
    caption: '',
    takes: [take],
    extend: true,
    rng_seed: seed,
  })
}

export function createFromSref(name: string, seed: number) {
  return apiSend<ProfileItem>('/profiles/sref', 'POST', { name, sref_seed: seed })
}

// 混ぜた話者の表現をそのまま声として残す（合成した音声から作り直すと、聞いた声からずれる）。
// 参照音声はサーバーが同じ声で決まった文を読ませて作る
export function createFromMix(name: string, mix: readonly MixSource[], seed: number) {
  return apiSend<ProfileItem>('/profiles/mix', 'POST', {
    name,
    caption: '',
    voices: mix,
    rng_seed: seed,
  })
}
