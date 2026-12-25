// 目標の声がありそうな範囲を、手持ちの声の混ぜ具合の点群で表す。
// 距離は話者ベクトルで測る。試聴・保存には元の声の混ぜ具合をそのまま使う。
// 合成した音声から話者の表現を取り直すと、声がずれて音質も落ちる。

// vector は長さ1にそろえた話者ベクトル（voiceOf で作る）
export type Voice = { path: string; vector: readonly number[] }
export type Side = 'a' | 'b'
export type Choice = Side | 'skip'

export function voiceOf(path: string, vector: readonly number[]): Voice {
  return { path, vector: normalize(vector) }
}

export type MixPart = { audio: string; weight: number }

// 手持ちの声の重み（voices と同じ並び）
export type Weights = readonly number[]

// 手持ちの声 i, j の間に A と B を置く。点 x が A に近いのは x・(vᵢ − vⱼ) > cut のとき。
type Split = { pair: readonly [number, number]; cut: number }
type Answer = Split & { choice: Choice }

// 候補の範囲。points は手持ちの声の混ぜ合わせ（和が1。全体の中）の点の群れ
export type Region = {
  voices: readonly Voice[]
  points: readonly Weights[]
  answers: readonly Answer[]
  seed: number
}

export type Round = Split & { center: Weights; a: Weights; b: Weights }

const POINTS = 600
// アンケートの少し外まで探す。外挿しすぎると声が崩れるので、負の重みの合計を制限する。
const REACH = 0.35
// 手持ちの声が増えても、点が均等な混ぜ合わせに集中しないよう、ディリクレ分布の濃度の和を固定する。
const CONCENTRATION = 0.9
// 選び間違いを後で取り戻せるよう、反対側にも点を残す。
const KEEP_OTHER = 0.05
// 端に寄ったときも、2人の間隔の36%までは聞き比べの幅を確保する。
const MIN_RADIUS = 0.18
const MOVES = 6
const MOVE_SIZE = 0.15

export function regionOf(voices: readonly Voice[], seed: number): Region {
  const random = rng(seed)
  return {
    voices,
    points: Array.from({ length: POINTS }, () => scatter(voices.length, random)),
    answers: [],
    seed,
  }
}

// 手持ちの声が増えたら群れに加える。前からある点では、新しい声の重みは 0 から始まり、
// 答えるたびの揺らしで流れ込む
export function withVoices(region: Region, voices: readonly Voice[]): Region {
  if (voices.length === region.voices.length) return region
  return { ...region, voices, points: region.points.map((p) => pad(p, voices.length)) }
}

// どの組でも、2人を結ぶ軸への射影の中央値に垂直二等分面を合わせる。
// その中で、候補の広がりと A・B の距離の積が大きい組ほど、違いが聞き取りやすく絞り込める。
export function roundOf(region: Region): Round {
  const { voices, points, answers } = region
  const center = centerOf(points)
  const gram = gramOf(voices)
  const projected = points.map((p) => gram.map((row) => dot(row, p)))
  let best: Round | undefined
  let bestGain = -1
  // 直前と同じ組を避け、直近4問で聞いた声の組ほど優先度を下げる。
  const recent = answers.slice(-4)
  for (let i = 0; i < voices.length; i++) {
    for (let j = i + 1; j < voices.length; j++) {
      const squared = 2 - 2 * gram[i]![j]!
      if (squared < 1e-12) continue
      const along = projected.map((p) => p[i]! - p[j]!).toSorted((x, y) => x - y)
      const middle = (along.length - 1) / 2
      const cut = (along[Math.floor(middle)]! + along[Math.ceil(middle)]!) / 2
      // vⱼ を 0、vᵢ を 1 とすると、中点の射影は 0。端に寄るほど、遠い方を近づける。
      // 外挿は端で A と B が聞き分けにくくなるときだけにする。
      const mid = 0.5 + cut / squared
      const room = Math.min(mid, 1 - mid)
      const radius = Math.min(Math.max(room, MIN_RADIUS), room + REACH)
      if (radius <= 0) continue
      const same = (prev: Answer) => prev.pair[0] === i && prev.pair[1] === j
      const spread = along.reduce((s, x) => s + Math.abs(x - cut), 0)
      const gain =
        recent.length && same(recent.at(-1)!)
          ? 0
          : (spread * radius) / (1 + recent.filter(same).length)
      if (gain <= bestGain) continue
      bestGain = gain
      const at = (t: number) => voices.map((_, k) => (k === i ? t : k === j ? 1 - t : 0))
      best = { center, pair: [i, j], cut, a: at(mid + radius), b: at(mid - radius) }
    }
  }
  // 手持ちがすべて同じ声なら分けられない。次の声を待つ間も操作できるようにする。
  return best ?? { center, pair: [0, 0], cut: 0, a: center, b: center }
}

// 今回の答えで選んだ側を増やす。既存の点は過去の答えを反映済みなので、
// 過去の答えを使うのは、点を別の場所へ動かしてよいか判定するときだけ。
export function answer(region: Region, round: Round, choice: Choice): Region {
  const { voices, points } = region
  const answers = [...region.answers, { pair: round.pair, cut: round.cut, choice }]
  if (choice === 'skip') return { ...region, answers }

  const gram = gramOf(voices)
  const matches = answers
    .filter((a) => a.choice !== 'skip')
    .map(({ pair: [i, j], cut, choice: side }) => {
      const axis = gram.map((row) => row[i]! - row[j]!)
      return (p: Weights) => (side === 'a' ? dot(p, axis) > cut : dot(p, axis) <= cut)
    })
  const chosen = matches.at(-1)!
  const selected = points.filter(chosen)
  const other = points.filter((p) => !chosen(p))
  if (!selected.length || !other.length) return { ...region, answers }

  const random = rng(region.seed + 104729 * answers.length)
  const misses = (p: Weights) => matches.reduce((n, fits) => n + (fits(p) ? 0 : 1), 0)
  const keep = Math.round(points.length * (1 - KEEP_OTHER))
  function draw(group: readonly Weights[], count: number, side: boolean) {
    return Array.from({ length: count }, (_, index) => {
      let cur = group[resampleIndex(index, count, group.length)]!
      let score = misses(cur)
      // 後から増えた声も試し、残りは近くで少しずつ重みを移す。過去の答えと矛盾する
      // 回数が増える移動ほど採用しにくくする（メトロポリス法）。
      for (let k = 0; k < MOVES; k++) {
        const next = k < 2 ? scatter(voices.length, random) : nudge(cur, random)
        if (!next || chosen(next) !== side) continue
        const nextScore = misses(next)
        if (random() < (KEEP_OTHER / (1 - KEEP_OTHER)) ** (nextScore - score)) {
          cur = next
          score = nextScore
        }
      }
      // 複製した点が重なると次の中央値で分けられない。同じ側の別の点へ少しだけ寄せる。
      const near = group[Math.floor(random() * group.length)]!
      const pull = 0.1 * random()
      return cur.map((v, k) => v + (near[k]! - v) * pull)
    })
  }
  const next = [...draw(selected, keep, true), ...draw(other, points.length - keep, false)]
  return { ...region, points: next, answers }
}

// 点の並びには前問の選択が反映されているので、片側の先頭だけから取り直すと偏る。
function resampleIndex(index: number, count: number, size: number) {
  //@ verify
  //@ requires 0 <= index && index < count && size > 0
  //@ ensures 0 <= \result && \result < size
  //@ ensures \result * count <= index * size && index * size < (\result + 1) * count
  return Math.floor((index * size) / count)
}

// 見立ての微小な成分は混ぜない。短い素材が1本でも残ると、合成時に全員がその長さに切られる。
function centerOf(points: readonly Weights[]) {
  const center = mean(points)
  const kept = center.map((w) => (Math.abs(w) < 0.02 ? 0 : w))
  const total = kept.reduce((s, w) => s + w, 0)
  if (total <= 0 || negative(kept) > REACH * total) return center
  return kept.map((w) => w / total)
}

export function mixOf(voices: readonly Voice[], weights: Weights): MixPart[] {
  // 小さな重みを落としたり丸めたりすると、耳で比べる2人と地図の切れ目がずれる。
  return voices
    .map((voice, i) => ({ audio: voice.path, weight: weights[i] ?? 0 }))
    .filter((part) => Math.abs(part.weight) > 1e-12)
}

// 混ぜた声の見込みの話者ベクトル
export function combine(voices: readonly Voice[], weights: Weights) {
  return weighted(
    voices.map((v) => v.vector),
    voices.map((_, k) => weights[k] ?? 0),
  )
}

// 群れの広がり（話者ベクトルでの、中心からの距離の2乗平均の平方根）
export function spreadOf(region: Region) {
  const gram = gramOf(region.voices)
  const center = mean(region.points)
  const sum = region.points.reduce((s, p) => s + quad(gram, sub(p, center)), 0)
  return Math.sqrt(Math.max(0, sum / region.points.length))
}

// 手持ちの声どうしの内積。問いのたびに長い話者ベクトル同士を掛け直さず、重みのまま計算する。
//@ skip
const grams = new WeakMap<readonly Voice[], number[][]>()

function gramOf(voices: readonly Voice[]): number[][] {
  const cached = grams.get(voices)
  if (cached) return cached
  const gram = voices.map((x) => voices.map((y) => dot(x.vector, y.vector)))
  grams.set(voices, gram)
  return gram
}

function project(frame: Frame, x: readonly number[]) {
  const d = sub(x, frame.origin)
  return [dot(d, frame.axes[0]), dot(d, frame.axes[1])] as const
}

export type MapPoint = readonly [number, number]

// 1回の2択と、そのときの候補の範囲
export type Step = { region: Region; round: Round }

export type MapData = {
  // 手持ちの声（アンケートの範囲のふち）
  voices: MapPoint[]
  // 全体のふち（手持ちの声から外挿で届く点）
  whole: MapPoint[]
  // いまの候補の範囲
  region: MapPoint[]
  // これまでの見立て（最初から今まで）
  trail: MapPoint[]
  a: MapPoint
  b: MapPoint
}

export function mapOf(steps: readonly Step[]): MapData {
  const last = steps.at(-1)!
  const { region, round } = last
  const frame = frameOf(last, steps[0]!)
  // 手持ちの声は末尾に増えるので、以前の短い重みでも同じ座標を使える。
  const voices = region.voices.map((v) => project(frame, v.vector))
  const xs = voices.map(([x]) => x)
  const ys = voices.map(([, y]) => y)
  const at = (w: Weights): MapPoint => [dot(w, xs), dot(w, ys)]
  // 全体の角は (1 + REACH)·vᵢ − REACH·vⱼ
  const whole = voices.flatMap((p, i) =>
    voices
      .filter((_, j) => j !== i)
      .map((q): MapPoint => [(1 + REACH) * p[0] - REACH * q[0], (1 + REACH) * p[1] - REACH * q[1]]),
  )
  return {
    voices,
    whole,
    region: region.points.map(at),
    trail: steps.map((s) => at(s.round.center)),
    a: at(round.a),
    b: at(round.b),
  }
}

// 横軸は A から B への向き。縦軸に初期位置からの移動の残りを取ると、
// 問いごとに地図が回転しても、スタートから今の見立てまでの距離は縮まない。
type Frame = { origin: readonly number[]; axes: readonly [readonly number[], readonly number[]] }

function frameOf({ region, round }: Step, first: Step): Frame {
  const { voices } = region
  const origin = combine(voices, round.center)
  const across = normalize(sub(combine(voices, round.b), combine(voices, round.a)))
  const off = (x: readonly number[]) => {
    const d = sub(x, origin)
    const along = dot(d, across)
    return d.map((v, i) => v - along * across[i]!)
  }
  let up = off(combine(first.region.voices, first.round.center))
  if (dot(up, up) < 1e-18) {
    // 初回や、横軸だけで移動を表せるときは、手持ちの声の広がりを見せる。
    for (const voice of voices) {
      const d = off(voice.vector)
      if (dot(d, d) > dot(up, up)) up = d
    }
  }
  return { origin, axes: [across, dot(up, up) < 1e-18 ? up.map(() => 0) : normalize(up)] }
}

// 遠い声が加わると全体も広がる。各問で手持ちの声の広がりを単位にしてから初回と比べる。
function relativeSpread(region: Region) {
  const { voices } = region
  const centroid = mean(voices.map((v) => v.vector))
  // 各ベクトルは長さ1なので、重心からの距離の2乗平均は 1 − |重心|²。
  const scale = Math.sqrt(Math.max(0, 1 - dot(centroid, centroid)))
  return scale > 0 ? spreadOf(region) / scale : 0
}

export function spreadsOf(steps: readonly Step[]) {
  const first = relativeSpread(steps[0]!.region)
  const spreads = [1]
  for (const { region } of steps.slice(1)) {
    // 見送った問いの間に届いた声は、次にどちらかを選ぶまで点群に入らない。
    spreads.push(
      region.answers.at(-1)?.choice === 'skip' || first === 0
        ? spreads.at(-1)!
        : relativeSpread(region) / first,
    )
  }
  return spreads
}

// Σ weights[k]·rows[k]
function weighted(rows: readonly (readonly number[])[], weights: readonly number[]) {
  return Array.from({ length: rows[0]!.length }, (_, i) =>
    rows.reduce((acc, row, k) => acc + weights[k]! * row[i]!, 0),
  )
}

// 2つの声のあいだで重みを少し移す。全体の外に出たら null
function nudge(p: Weights, random: () => number): Weights | null {
  const n = p.length
  if (n < 2) return null
  const i = Math.floor(random() * n)
  const j = (i + 1 + Math.floor(random() * (n - 1))) % n
  const delta = (2 * random() - 1) * MOVE_SIZE
  const next = [...p]
  next[i]! += delta
  next[j]! -= delta
  return negative(next) > REACH ? null : next
}

// 全体に散らした点。手持ちの声の混ぜ合わせを、均等な混ぜ合わせを中心に (1 + REACH) 倍に広げる
function scatter(n: number, random: () => number) {
  return dirichlet(n, random, CONCENTRATION / n).map((w) => (1 + REACH) * w - REACH / n)
}

function negative(w: Weights) {
  return -w.reduce((s, v) => s + Math.min(0, v), 0)
}

function mean(points: readonly Weights[]) {
  return weighted(
    points,
    points.map(() => 1 / points.length),
  )
}

function quad(gram: number[][], d: Weights) {
  return gram.reduce((s, row, i) => s + d[i]! * dot(row, d), 0)
}

function pad(p: Weights, n: number) {
  return p.length >= n ? p : [...p, ...Array.from({ length: n - p.length }, () => 0)]
}

function dirichlet(n: number, random: () => number, alpha: number) {
  const e = Array.from({ length: n }, () => gamma(alpha, random))
  const total = e.reduce((s, v) => s + v, 0)
  return e.map((v) => v / total)
}

// ガンマ分布（Marsaglia–Tsang。alpha < 1 は alpha + 1 から引いて縮める）
function gamma(alpha: number, random: () => number): number {
  if (alpha < 1) return gamma(alpha + 1, random) * random() ** (1 / alpha)
  const d = alpha - 1 / 3
  const c = 1 / Math.sqrt(9 * d)
  for (;;) {
    let x: number
    let v: number
    do {
      x = Math.sqrt(-2 * Math.log(1 - random())) * Math.cos(2 * Math.PI * random())
      v = 1 + c * x
    } while (v <= 0)
    v = v * v * v
    const u = random()
    if (Math.log(u) < 0.5 * x * x + d - d * v + d * Math.log(v)) return d * v
  }
}

// 決まった種から決まった並びを返す乱数（mulberry32）。同じ答えなら同じ群れになる
function rng(seed: number) {
  let s = seed >>> 0
  return () => {
    s = (s + 0x6d2b79f5) >>> 0
    let t = s
    t = Math.imul(t ^ (t >>> 15), t | 1)
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61)
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296
  }
}

function sub(x: readonly number[], y: readonly number[]) {
  return x.map((v, i) => v - y[i]!)
}

// 内積
export function dot(x: readonly number[], y: readonly number[]) {
  let total = 0
  for (let i = 0; i < x.length; i++) total += x[i]! * y[i]!
  return total
}

export function normalize(x: readonly number[]) {
  const norm = Math.sqrt(dot(x, x))
  return norm > 0 ? x.map((v) => v / norm) : [...x]
}
