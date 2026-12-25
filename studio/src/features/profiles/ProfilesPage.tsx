import { useSuspenseQuery } from '@tanstack/react-query'
import { useNavigate, useSearch } from '@tanstack/react-router'
import { useRef, useState } from 'react'

import { ListDetail } from '@/components/ListDetail'
import { PageHeader } from '@/components/PageHeader'
import { PlayerBar } from '@/components/PlayerBar'
import { useTransientStatus } from '@/lib/useTransientStatus'

import { healthQueryOptions } from '../health/queries'
import { NewProfile } from './NewProfile'
import { ProfileCard } from './ProfileCard'
import { ProfileList } from './ProfileList'
import { type ProfileStatus, profilesQueryOptions } from './queries'
import { ToneEditor } from './ToneEditor'
import { VoiceWorkbench } from './VoiceWorkbench'

// URL の ?id= で開くプロファイルを選ぶ。'new' は作成フォーム。省くと使用中のものを開く
export const NEW_PROFILE = 'new'

export function ProfilesPage() {
  const { data: profiles } = useSuspenseQuery(profilesQueryOptions())
  const { data: health } = useSuspenseQuery(healthQueryOptions())
  const steps = health?.tts.pdd_steps ?? undefined
  const { id, fold } = useSearch({ from: '/profiles' })
  const navigate = useNavigate({ from: '/profiles' })
  const [rawStatus, setStatus] = useState<ProfileStatus | null>(null)
  const status = useTransientStatus(rawStatus)
  const audioRef = useRef<HTMLAudioElement>(null)

  const activeItem = profiles.items.find((item) => item.id === profiles.active)
  // 消された ID や古いブックマークは、使用中（無ければ先頭）に落とす
  const selected =
    id === NEW_PROFILE
      ? null
      : (profiles.items.find((item) => item.id === id) ?? activeItem ?? profiles.items[0] ?? null)

  function select(next: string | undefined) {
    void navigate({ search: { id: next } })
  }

  // 「素材から作る」で追っている仕事を URL に残す（再読み込みしても、進み具合を追い直せる）
  function showFold(job: string | undefined) {
    void navigate({ search: (prev) => ({ ...prev, fold: job }), replace: true })
  }

  function play(url: string) {
    const player = audioRef.current
    if (!player) return
    player.src = url
    // autoplay 拒否など。読み込みの失敗は <audio> の onError で拾う
    void player.play().catch(() => {})
  }

  return (
    <>
      <ListDetail
        header={
          <PageHeader
            title="プロファイル"
            description="プロファイルは声（参照音声か、保存した声そのもの）と caption（話し方の指示）、要約の口調の組です。試聴しながら caption を直せます。切り替えは次の読み上げから効き、再起動は要りません。"
            status={status}
          />
        }
        list={
          <ProfileList
            items={profiles.items}
            active={profiles.active}
            selected={selected?.id ?? null}
            onSelect={select}
            onCreate={() => select(NEW_PROFILE)}
          />
        }
      >
        {selected === null ? (
          <NewProfile
            voices={profiles.items}
            srefAvailable={steps !== undefined}
            // v5 のプロファイルの caption は話し方の指示なので、声の描写に流用しない。
            initialCaption={steps === undefined ? (activeItem?.caption ?? '') : ''}
            anchorText={health?.tts.anchor_text ?? ''}
            sampler={health?.tts.sampler}
            pairvoiceDown={health === null}
            onPlay={play}
            onStatus={setStatus}
            onCreated={select}
            foldJob={fold}
            onFoldJob={showFold}
          />
        ) : (
          // プロファイルを移ったら、試聴の入力とテイクは持ち越さない
          <div key={selected.id} className="space-y-8">
            <ProfileCard
              item={selected}
              voices={profiles.items}
              isActive={selected.id === profiles.active}
              unmuffleAvailable={profiles.unmuffle_available}
              onPlay={play}
              onStatus={setStatus}
              onDeleted={() => select(undefined)}
              onCreated={select}
            />
            {/* ランダムの声は caption と口調を持たず、選んだメンバーのものを使う */}
            {selected.source !== 'random' && (
              <>
                <VoiceWorkbench
                  profileId={selected.id}
                  adoptedCaption={selected.caption}
                  sampler={health?.tts.sampler}
                  pddSteps={steps}
                  pairvoiceDown={health === null}
                  onPlay={play}
                  onStatus={setStatus}
                />
                <ToneEditor item={selected} onStatus={setStatus} />
              </>
            )}
          </div>
        )}
      </ListDetail>
      <audio
        ref={audioRef}
        hidden
        // 合成は成功しても、ファイルが消えていれば再生は無言で終わる。鳴らない理由を出す
        onError={() => setStatus({ message: '音声を再生できませんでした', isError: true })}
      />
      <PlayerBar audioRef={audioRef} />
    </>
  )
}
