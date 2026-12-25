import { useState } from 'react'

import { PlayButton } from '@/components/PlayButton'
import { SPOKEN } from '@/components/spoken'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Textarea } from '@/components/ui/textarea'
import type { ModelState, SamplerOverrides } from '@/lib/api-types'

import { Field } from './Field'
import { createFromSref, createFromTake } from './mixSynth'
import type { ProfileStatus } from './queries'
import { initialValues, MAX_CANDIDATES } from './samplerKnobs'
import { SaveAsProfile } from './SaveAsProfile'
import { useAnchoredText } from './useAnchoredText'
import type { Playback } from './useProfilePlayer'
import { SREF_SEED_LIMIT, type Take, useTakes } from './useTakes'

type Props = {
  sref?: boolean
  srefState?: ModelState
  playback?: Playback | null
  initialCaption: string
  // 候補に読ませる文。pairvoice が止まっている間は空。
  anchorText: string
  sampler?: SamplerOverrides
  pairvoiceDown: boolean
  onPlayCandidate: (relativePath: string) => void
  onStatus: (status: ProfileStatus) => void
  onCreated: (id: string) => void
}

// caption から作るときは試聴音声、声質ガチャでは声のシードから、選んだ声を保存する。
export function DesignProfile({
  sref = false,
  srefState,
  playback,
  initialCaption,
  anchorText,
  sampler,
  pairvoiceDown,
  onPlayCandidate,
  onStatus,
  onCreated,
}: Props) {
  const [caption, setCaption] = useState(initialCaption)
  const [text, setText] = useAnchoredText(anchorText)
  const [count, setCount] = useState(3)
  const [seedText, setSeedText] = useState('')
  const seed = seedText.trim() === '' ? null : Number(seedText)
  const validSeed = seed === null || (/^\d+$/.test(seedText.trim()) && seed < SREF_SEED_LIMIT)
  const mode = sref ? 'sref' : 'design'
  const candidateCount = seed === null ? count : 1
  const { takes, running, start, stop } = useTakes({ onReady: onPlayCandidate })
  const canGenerate =
    !running && !pairvoiceDown && text.trim() !== '' && (sref ? validSeed : caption.trim() !== '')

  function hint() {
    if (!sref)
      return 'caption から seed だけ変えた候補を作ります。選んだ候補の声をそのまま保存します。'
    if (takes.some((take) => take.status === 'done'))
      return '生成済みの候補は再生ボタンで何度でも聴けます。'
    if (srefState === 'downloading') return 'Sref のモデルをダウンロード中です（約103 MB）。'
    if (srefState === 'loading') return 'Sref のモデルを読み込んでいます。'
    if (srefState === 'loaded') return 'Sref の準備ができています。'
    return 'モデルが手元にない場合のみ、初回に約103 MBをダウンロードします。'
  }

  function generate() {
    if (!canGenerate) return
    start({
      input: {
        text,
        caption: sref ? '' : caption.trim(),
        values: initialValues(sampler),
        sampler: {},
        mode,
      },
      count: candidateCount,
      seedBase: seed,
    })
  }

  return (
    <div className="max-w-2xl space-y-5">
      {sref ? (
        <Field
          label="声のシード"
          htmlFor="sref-seed"
          hint="空欄ならランダムに声を作ります。同じ番号で別の文も試せます。"
        >
          <div className="flex items-center gap-2">
            <Input
              id="sref-seed"
              className="max-w-48 font-mono"
              inputMode="numeric"
              placeholder="ランダム"
              value={seedText}
              aria-invalid={!validSeed}
              onChange={(e) => setSeedText(e.target.value)}
            />
            {seed !== null && (
              <Button variant="ghost" size="sm" onClick={() => setSeedText('')}>
                ランダムに戻す
              </Button>
            )}
          </div>
          {!validSeed && (
            <p className="text-xs text-destructive">0〜999999999 の整数を入力してください。</p>
          )}
        </Field>
      ) : (
        <Field
          label="caption"
          htmlFor="design-caption"
          hint="作りたい声の高さや声質を書きます。保存後にプロファイルの caption で話し方を指定できます。"
        >
          <Textarea
            id="design-caption"
            rows={3}
            value={caption}
            placeholder="若い女性の声。やや低めで、丸く温かい声。"
            onChange={(e) => setCaption(e.target.value)}
          />
        </Field>
      )}
      <Field label="候補" hint={hint()}>
        <div className="tray space-y-3">
          <div>
            <label htmlFor={`${mode}-text`} className="mb-1.5 block text-xs text-muted-foreground">
              候補に読ませる文
            </label>
            <Textarea
              id={`${mode}-text`}
              rows={2}
              className={SPOKEN}
              value={text}
              onChange={(e) => setText(e.target.value)}
            />
          </div>
          <div className="flex flex-wrap items-center gap-3">
            <label htmlFor={`${mode}-count`} className="text-xs text-muted-foreground">
              候補数 <span className="font-mono text-foreground">{candidateCount}</span>
            </label>
            <input
              id={`${mode}-count`}
              type="range"
              min={1}
              max={MAX_CANDIDATES}
              step={1}
              value={candidateCount}
              disabled={running || seed !== null}
              onChange={(e) => setCount(Number(e.target.value))}
            />
            <Button
              variant="outline"
              size="sm"
              className="ml-auto"
              disabled={!running && !canGenerate}
              onClick={running ? stop : generate}
            >
              {running ? '中止' : sref ? '声を引く' : '候補を作る'}
            </Button>
          </div>
          {pairvoiceDown && (
            <p className="text-xs text-destructive">pairvoice が止まっているので作れません。</p>
          )}
          {takes.length > 0 && (
            <ul aria-label="候補" className="space-y-2 border-t border-input pt-3">
              {takes.map((take) => (
                <CandidateRow
                  key={take.id}
                  take={take}
                  playback={
                    take.relativePath && playback?.relativePath === take.relativePath
                      ? playback
                      : null
                  }
                  onUseSeed={sref ? () => setSeedText(String(take.seed)) : undefined}
                  onPlay={onPlayCandidate}
                  onStatus={onStatus}
                  onCreated={onCreated}
                />
              ))}
            </ul>
          )}
        </div>
      </Field>
    </div>
  )
}

type RowProps = {
  take: Take
  playback?: Playback | null
  onUseSeed?: () => void
  onPlay: (relativePath: string) => void
  onStatus: (status: ProfileStatus) => void
  onCreated: (id: string) => void
}

function CandidateRow({ take, playback, onUseSeed, onPlay, onStatus, onCreated }: RowProps) {
  const relativePath = take.relativePath

  return (
    <li className="flex flex-wrap items-center gap-2">
      <PlayButton
        size="sm"
        aria-label={`候補 #${take.id} を再生`}
        disabled={!relativePath}
        onClick={() => relativePath && onPlay(relativePath)}
      />
      <span className="text-sm font-medium">#{take.id}</span>
      <span className="font-mono text-xs text-muted-foreground">seed {take.seed}</span>
      {onUseSeed && take.status === 'done' && (
        <Button variant="ghost" size="sm" onClick={onUseSeed}>
          この番号を使う
        </Button>
      )}
      {take.status === 'waiting' && <span className="text-xs text-muted-foreground">待機中</span>}
      {take.status === 'running' && <span className="text-xs text-muted-foreground">生成中…</span>}
      {take.status === 'error' && <span className="text-xs text-destructive">{take.message}</span>}
      {take.status === 'done' && relativePath && (
        <div className="ml-auto">
          <SaveAsProfile
            label={`候補 #${take.id}`}
            create={(name) =>
              take.input.mode === 'sref'
                ? createFromSref(name, take.seed)
                : createFromTake(name, relativePath, take.seed)
            }
            onStatus={onStatus}
            onCreated={onCreated}
          />
        </div>
      )}
      {playback && (
        <div
          role={playback.isError ? 'alert' : 'status'}
          className={playback.isError ? 'w-full text-xs text-destructive' : 'text-xs'}
        >
          <span>{playback.message}</span>
          {playback.wav && (
            <a className="ml-2 underline" href={playback.wav} download={`voice-${take.seed}.wav`}>
              WAVを保存
            </a>
          )}
        </div>
      )}
    </li>
  )
}
