import { motion } from 'motion/react'
import { useMemo } from 'react'

import type { MapData, MapPoint, Side } from './voiceRegion'

type Props = { map: MapData; playing: Side | null }

const W = 360
const H = 220
const PAD = 22

const SIDE_COLOR = { a: 'var(--pick-a)', b: 'var(--pick-b)' } as const

// A と B の向きを横軸に取り、カードと同じく左を A、右を B にする。
// 問いごとに座標系が変わるので、点と切れ目は同時に切り替える。
export function VoiceMap({ map, playing }: Props) {
  const shape = useMemo(() => {
    const { sx, sy } = scales(map)
    const at = (p: MapPoint): MapPoint => [sx(p[0]), sy(p[1])]
    const trail = map.trail.map(at)
    const [a, b] = [at(map.a), at(map.b)]
    const voices = map.voices.map(at)
    const whole = map.whole.map(at)
    const region = map.region.map(at)
    const mid = (a[0] + b[0]) / 2
    return {
      trail,
      best: trail.at(-1)!,
      a,
      b,
      voices,
      region,
      counts: {
        a: region.filter(([x]) => x < mid).length,
        b: region.filter(([x]) => x > mid).length,
      },
      whole: hull(whole),
      survey: hull(voices),
      narrowed: hull(core(region, trail.at(-1)!)),
      mid,
    }
  }, [map])
  const { trail, best, a, b, voices, region, whole, survey, narrowed, mid } = shape

  return (
    <figure className="space-y-2">
      <Legend counts={shape.counts} />
      <div>
        <svg
          viewBox={`0 0 ${W} ${H}`}
          className="w-full rounded-lg border bg-background"
          role="img"
          aria-label="声の地図。全体とアンケートの範囲、いまの候補の範囲、見立てと道のり、A と B と切れ目"
        >
          <defs>
            <pattern
              id="voice-map-hatch"
              width={6}
              height={6}
              patternUnits="userSpaceOnUse"
              patternTransform="rotate(45)"
            >
              <line x1={0} y1={0} x2={0} y2={6} className="stroke-foreground" strokeWidth={1} />
            </pattern>
          </defs>
          <rect width={mid} height={H} fill={SIDE_COLOR.a} opacity={0.07} />
          <rect x={mid} width={W - mid} height={H} fill={SIDE_COLOR.b} opacity={0.07} />
          {/* 全体（手持ちの声から外挿で届く範囲） */}
          <polygon
            points={outline(whole)}
            fill="none"
            className="stroke-muted-foreground"
            strokeOpacity={0.6}
            strokeWidth={1}
            strokeDasharray="4 3"
            strokeLinejoin="round"
          />
          {/* アンケートの範囲（手持ちの声が囲む範囲） */}
          <polygon
            points={outline(survey)}
            className="fill-muted stroke-muted-foreground"
            fillOpacity={0.35}
            strokeOpacity={0.5}
            strokeWidth={1}
            strokeLinejoin="round"
          />
          {/* いまの候補の範囲 */}
          <polygon
            points={outline(narrowed)}
            fill="url(#voice-map-hatch)"
            className="stroke-foreground"
            fillOpacity={0.35}
            strokeOpacity={0.6}
            strokeWidth={1.25}
            strokeLinejoin="round"
          />
          {region.map(([x, y], i) => (
            <circle
              key={i}
              cx={x}
              cy={y}
              r={1}
              fill={x < mid ? SIDE_COLOR.a : SIDE_COLOR.b}
              opacity={0.32}
            />
          ))}
          <line
            x1={mid}
            x2={mid}
            y1={0}
            y2={H}
            className="stroke-muted-foreground"
            strokeWidth={1.5}
            strokeDasharray="5 4"
          />
          {/* 手持ちの声 */}
          {voices.map(([x, y], i) => (
            <circle
              key={i}
              cx={x}
              cy={y}
              r={3}
              className="fill-background stroke-muted-foreground"
              strokeWidth={1}
              strokeDasharray="2 1.5"
            />
          ))}
          {/* 見立ての道のり */}
          <polyline
            points={outline(trail)}
            fill="none"
            className="pointer-events-none stroke-foreground"
            strokeOpacity={0.45}
            strokeWidth={1.5}
            strokeLinejoin="round"
          />
          {trail.slice(0, -1).map(([x, y], i) => (
            <circle
              key={i}
              cx={x}
              cy={y}
              r={i === 0 ? 4 : 2}
              className={i === 0 ? 'fill-background stroke-foreground' : 'fill-foreground'}
              opacity={i === 0 ? 1 : 0.3 + (0.4 * (i + 1)) / trail.length}
            />
          ))}
          {/* いまの見立て */}
          <circle
            cx={best[0]}
            cy={best[1]}
            r={4.5}
            className="fill-foreground stroke-background"
            strokeWidth={2}
          />
          {(['a', 'b'] as const).map((side) => {
            const [x, y] = side === 'a' ? a : b
            return (
              <g key={side} transform={`translate(${x} ${y})`}>
                {playing === side && (
                  <motion.circle
                    r={11}
                    fill="none"
                    stroke={SIDE_COLOR[side]}
                    strokeWidth={2}
                    animate={{ r: [11, 22], opacity: [0.7, 0] }}
                    transition={{ duration: 1.1, repeat: Infinity, ease: 'easeOut' }}
                  />
                )}
                <circle
                  r={11}
                  className="fill-background"
                  stroke={SIDE_COLOR[side]}
                  strokeWidth={2.5}
                />
                <text
                  textAnchor="middle"
                  dominantBaseline="central"
                  className="fill-foreground text-[11px] font-semibold"
                >
                  {side.toUpperCase()}
                </text>
              </g>
            )
          })}
        </svg>
      </div>
    </figure>
  )
}

function Legend({ counts }: { counts: Record<Side, number> }) {
  return (
    <ul className="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-muted-foreground">
      {(['a', 'b'] as const).map((side) => (
        <li key={side} className="flex items-center gap-1.5">
          <span
            className="size-3 rounded-full border-2 bg-background"
            style={{ borderColor: SIDE_COLOR[side] }}
          />
          {side.toUpperCase()} 側 {counts[side]}点
        </li>
      ))}
      <li className="flex items-center gap-1.5">
        <span className="size-2.5 rounded-full border border-foreground" />
        初期位置
      </li>
      <li className="flex items-center gap-1.5">
        <span className="size-2.5 rounded-full bg-foreground" />
        見つけた声
      </li>
      <li className="flex items-center gap-1.5">
        <span className="h-px w-5 bg-foreground/50" />
        道のり
      </li>
      <li className="flex items-center gap-1.5">
        <span className="size-3 rounded-sm border border-foreground/60 bg-[repeating-linear-gradient(45deg,currentColor_0_1px,transparent_1px_4px)]" />
        いまの候補の範囲
      </li>
      <li className="flex items-center gap-1.5">
        <span className="size-3 rounded-sm border border-muted-foreground/50 bg-muted/60" />
        アンケートの範囲
      </li>
      <li className="flex items-center gap-1.5">
        <span className="size-3 rounded-sm border border-dashed border-muted-foreground" />
        全体
      </li>
      <li className="flex items-center gap-1.5">
        <span className="size-2 rounded-full border border-dashed border-muted-foreground" />
        手持ちの声
      </li>
    </ul>
  )
}

// 地図の座標を SVG の座標へ。すべての点が収まるようにし、縦横の縮尺をそろえる
// （距離が見た目どおりになるように）
function scales(map: MapData) {
  const all = [...map.whole, ...map.voices, ...map.region, ...map.trail, map.a, map.b]
  const xs = all.map((p) => p[0])
  const ys = all.map((p) => p[1])
  const [minX, maxX, minY, maxY] = [
    Math.min(...xs),
    Math.max(...xs),
    Math.min(...ys),
    Math.max(...ys),
  ]
  const k = Math.min((W - 2 * PAD) / (maxX - minX || 1), (H - 2 * PAD) / (maxY - minY || 1))
  const [cx, cy] = [(minX + maxX) / 2, (minY + maxY) / 2]
  return {
    sx: (x: number) => W / 2 + (x - cx) * k,
    sy: (y: number) => H / 2 - (y - cy) * k,
  }
}

// 点たちを囲むいちばん小さい凸多角形（Andrew の単調連鎖法）
function hull(points: readonly MapPoint[]): MapPoint[] {
  const sorted = points.toSorted((p, q) => p[0] - q[0] || p[1] - q[1])
  if (sorted.length < 3) return sorted
  return [...half(sorted), ...half(sorted.toReversed())]
}

// 凸包の片側（並べた順にたどり、左に曲がる点だけを残す）
function half(list: readonly MapPoint[]) {
  const out: MapPoint[] = []
  for (const p of list) {
    while (out.length >= 2 && cross(out.at(-2)!, out.at(-1)!, p) <= 0) out.pop()
    out.push(p)
  }
  return out.slice(0, -1)
}

function cross(o: MapPoint, p: MapPoint, q: MapPoint) {
  return (p[0] - o[0]) * (q[1] - o[1]) - (p[1] - o[1]) * (q[0] - o[0])
}

// 多角形の頂点を SVG の points 属性へ
function outline(points: readonly MapPoint[]) {
  return points.map((p) => p.join(',')).join(' ')
}

// 群れの芯。見立てから近い順に CORE の割合だけ残す（離れた少数の点で輪郭が膨らまないように）
const CORE = 0.85

function core(points: readonly MapPoint[], center: MapPoint) {
  const far = (p: MapPoint) => Math.hypot(p[0] - center[0], p[1] - center[1])
  return points.toSorted((p, q) => far(p) - far(q)).slice(0, Math.ceil(points.length * CORE))
}
