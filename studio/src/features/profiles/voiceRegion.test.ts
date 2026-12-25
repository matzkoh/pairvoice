import { expect, it } from 'vitest'

import {
  answer,
  combine,
  dot,
  mapOf,
  mixOf,
  normalize,
  regionOf,
  roundOf,
  spreadOf,
  spreadsOf,
  type Step,
  type Voice,
  voiceOf,
  withVoices,
} from './voiceRegion'

// 決定的な乱数（線形合同法）
function seeded(seed = 1) {
  let s = seed
  return () => {
    s = (s * 1103515245 + 12345) % 2 ** 31
    return s / 2 ** 31
  }
}

function gaussian(random: () => number) {
  return Math.sqrt(-2 * Math.log(1 - random())) * Math.cos(2 * Math.PI * random())
}

// 本物の声の話者ベクトルは大きな共通成分を持つ（作った声どうしの cos は 0.81〜0.99、平均 0.92）。
// 第0軸を共通成分にし、残りの軸を声ごとの違いにする
const DIM = 16
const COMMON = 3.4
const randomVoice = (random: () => number, path: string) =>
  voiceOf(path, [
    COMMON,
    ...Array.from({ length: DIM - 1 }, () => gaussian(random) / Math.sqrt(DIM - 1)),
  ])
const mean = (xs: readonly number[]) => xs.reduce((s, v) => s + v, 0) / xs.length
// 声どうしの違いの部分（共通成分を除く）での近さ。人が聞き分けるのはこちら
const likeness = (x: readonly number[], y: readonly number[]) =>
  dot(normalize(x.slice(1)), normalize(y.slice(1)))
const unit = (k: number, dim = 4) => Array.from({ length: dim }, (_, i) => (i === k ? 1 : 0))
const sum = (w: readonly number[]) => w.reduce((s, v) => s + v, 0)
const sub = (x: readonly number[], y: readonly number[]) => x.map((v, i) => v - y[i]!)

function basisVoices(n: number) {
  return Array.from({ length: n }, (_, k) => voiceOf(`v${k}`, unit(k, n)))
}

// 望みの声 target に近い方を選ぶ利用者。人と同じく、2つの近さが似ているほど選び間違える。
// 聞いている間に、手持ちの声が1問に2本ずつ増える
function simulate(seed: number, rounds: number) {
  const random = seeded(seed)
  const target = randomVoice(random, 'target').vector
  const voices: Voice[] = [0, 1, 2].map((i) => randomVoice(random, `v${i}`))
  let region = regionOf([...voices], seed)
  const gaps: number[] = []
  const first = likeness(combine(region.voices, roundOf(region).center), target)
  for (let r = 1; r <= rounds; r++) {
    const round = roundOf(region)
    const [a, b] = [combine(region.voices, round.a), combine(region.voices, round.b)]
    gaps.push(1 - likeness(a, b))
    const lean = likeness(a, target) - likeness(b, target)
    region = answer(region, round, random() < 1 / (1 + Math.exp(-8 * lean)) ? 'a' : 'b')
    voices.push(randomVoice(random, `a${r}`), randomVoice(random, `b${r}`))
    region = withVoices(region, [...voices])
  }
  const last = likeness(combine(region.voices, roundOf(region).center), target)
  return { first, last, gaps }
}

const negative = (w: readonly number[]) => -w.reduce((acc, v) => acc + Math.min(0, v), 0)

it('端まで寄っても、実際に合成する2人の等距離面で候補を二分する', () => {
  const voices = basisVoices(4)
  let region = regionOf(voices, 1)
  for (let k = 0; k < 16; k++) {
    const round = roundOf(region)
    const [a, b] = [round.a, round.b].map((weights) => {
      const mix = mixOf(voices, weights)
      expect(mix.length).toBeLessThanOrEqual(2)
      expect(sum(mix.map((p) => p.weight))).toBeCloseTo(1, 10)
      expect(negative(weights)).toBeLessThanOrEqual(0.35 + 1e-9)
      return voices.map((v) => mix.find((p) => p.audio === v.path)?.weight ?? 0)
    })
    const nearA = (x: readonly number[]) => {
      const da = sub(x, a!)
      const db = sub(x, b!)
      return dot(da, da) < dot(db, db)
    }
    expect(region.points.filter(nearA)).toHaveLength(region.points.length / 2)
    const targetA = nearA(voices[0]!.vector)
    region = answer(region, round, targetA ? 'a' : 'b')
    // 選び間違いを補えるよう、反対側にも5%残す。
    expect(region.points.filter((p) => nearA(p) === targetA)).toHaveLength(570)
  }
  expect(roundOf(region).center[0]).toBeGreaterThan(0.8)
})

it('手持ちが増えても初期位置に戻らず、選んだ声へ寄っていく', () => {
  const random = seeded(18)
  const voices = Array.from({ length: 24 }, (_, i) => randomVoice(random, String(i)))
  const target = voices[0]!.vector
  let region = regionOf(voices.slice(0, 3), 23)
  const distance = (x: readonly number[]) => Math.hypot(...sub(x, target))
  const estimate = () => combine(region.voices, roundOf(region).center)
  const start = distance(estimate())
  for (let k = 4; k <= voices.length; k++) {
    const round = roundOf(region)
    const { a, b, region: points } = mapOf([{ region, round }])
    expect(points.filter(([x]) => x < (a[0] + b[0]) / 2)).toHaveLength(300)
    const da = distance(combine(region.voices, round.a))
    const db = distance(combine(region.voices, round.b))
    region = answer(withVoices(region, voices.slice(0, k)), round, da < db ? 'a' : 'b')
  }
  expect(distance(estimate())).toBeLessThan(start * 0.3)
})

it('どちらとも言えないときは見立ても範囲も動かさずに切り方を変える', () => {
  const region = regionOf(basisVoices(5), 1)
  const round = roundOf(region)
  const next = answer(region, round, 'skip')
  expect(next.points).toEqual(region.points)
  expect(roundOf(next).pair).not.toEqual(round.pair)
})

it('離れた声が加わったときの絞り込みは、広がった手持ち全体に対して測る', () => {
  const voices = [
    voiceOf('a', [1, 0, 0]),
    voiceOf('b', [1, 0.1, 0.1]),
    voiceOf('c', [1, 0.1, 0]),
    voiceOf('d', [1, 0, 0.8]),
  ]
  const region = regionOf(voices.slice(0, 3), 1)
  const round = roundOf(region)
  const added = withVoices(region, voices)
  const next = answer(added, round, 'a')
  const skip = answer(added, round, 'skip')
  const spread = (r: typeof region) =>
    spreadsOf([
      { region, round },
      { region: r, round: roundOf(r) },
    ])[1]
  expect(spreadOf(next)).toBeGreaterThan(spreadOf(region))
  expect(spread(next)).toBeLessThan(1)
  expect(spread(skip)).toBe(1)
})

it('前の問いと同じ組は続けて出さない', () => {
  let region = regionOf(basisVoices(5), 2)
  let prev = roundOf(region)
  for (let k = 0; k < 6; k++) {
    region = answer(region, prev, 'a')
    const round = roundOf(region)
    expect(round.pair).not.toEqual(prev.pair)
    prev = round
  }
})

it('答えると、群れは選んだ側へ絞られて狭まる', () => {
  const region = regionOf(basisVoices(4), 1)
  const round = roundOf(region)
  const next = answer(region, round, 'a')
  const center = (r: typeof region) => combine(r.voices, roundOf(r).center)
  const [a, b] = [combine(region.voices, round.a), combine(region.voices, round.b)]
  const toward = (x: readonly number[]) => dot(x, a) - dot(x, b)
  expect(toward(center(next))).toBeGreaterThan(toward(center(region)))
  expect(spreadOf(next)).toBeLessThan(spreadOf(region))
  // 同じ答えなら同じ群れになる（戻ってやり直しても結果が変わらない）
  expect(answer(region, round, 'a').points).toEqual(next.points)
})

it('後から加わった声も、答えに合えば群れに入る', () => {
  const voices = basisVoices(5)
  const region = withVoices(regionOf(voices.slice(0, 3), 1), voices)
  expect(region.points.every((p) => p.length === 5 && p[3] === 0)).toBe(true)
  const next = answer(region, roundOf(region), 'b')
  expect(next.points.some((p) => p[3]! > 0.1 || p[4]! > 0.1)).toBe(true)
  // 点はどれも全体の中（負の重みの合計が上限以下）
  expect(next.points.every((p) => negative(p) <= 0.35 + 1e-9)).toBe(true)
})

it('揺らぐ答えのまま望みの声に近づき、A と B は最後まではっきり違う', () => {
  const runs = [1, 2, 3, 4, 5, 6, 7, 8].map((seed) => simulate(seed, 15))
  expect(mean(runs.map((r) => r.last))).toBeGreaterThan(mean(runs.map((r) => r.first)) + 0.2)
  // 声どうしの違いの部分で cos が 0 を下回る（まるで違う2人の声）ほど離れたまま
  expect(mean(runs.map((r) => r.gaps.at(-1)!))).toBeGreaterThan(0.8)
})

it('地図は、A から B への向きを横軸にして、手持ちの声と群れと見立ての道のりを描く', () => {
  const voices = basisVoices(4)
  const region = regionOf(voices, 1)
  const steps: Step[] = [{ region, round: roundOf(region) }]
  const next = answer(region, steps[0]!.round, 'b')
  steps.push({ region: next, round: roundOf(next) })
  const map = mapOf(steps)
  expect(map.voices).toHaveLength(4)
  expect(map.trail).toHaveLength(2)
  expect(map.region).toHaveLength(next.points.length)
  // 回転しても、初期位置と見立ての距離が地図上で縮まらない。
  const [start, end] = steps.map(({ round }) => combine(voices, round.center))
  expect(Math.hypot(...map.trail[0]!)).toBeCloseTo(Math.hypot(...sub(start!, end!)), 9)
  // A は左、B は右で、同じ高さ。見立ては原点
  expect(map.a[0]).toBeLessThan(0)
  expect(map.b[0]).toBeGreaterThan(0)
  expect(map.a[1]).toBeCloseTo(map.b[1])
  expect(map.trail.at(-1)![0]).toBeCloseTo(0)
  const spreads = spreadsOf(steps)
  expect(spreads[0]).toBe(1)
  expect(spreads[1]).toBeLessThan(1)
})
