import asyncio
import logging
import os
import threading
import time
import uuid

import numpy as np
import pytest

import pairvoice.lifecycle as lifecycle_module
from pairvoice import player as player_module
from pairvoice.config import Config, LLMConfig, MuteConfig, PlaybackConfig, TTSConfig
from pairvoice.curate import DEREVERB_CHUNK, DEREVERB_RATE, EDGE_PAD_SECONDS
from pairvoice.lifecycle import Engine, ModelUnavailable, MutedError, Superseded
from pairvoice.mute import MuteController
from pairvoice.wav import write_mono
from tests.fakes import (
    FakeBackend,
    FakeCurate,
    FakeProbe,
    InstantOutput,
    gather_results,
    wait_until,
)
from tests.test_curate import needs_ffmpeg, synth


class FakeLLM(FakeBackend):
    def __init__(self, **kwargs):
        super().__init__(name="llm", model="fake/llm", **kwargs)
        self.calls = []

    def generate(self, system, prompt, max_tokens=None):
        self.calls.append({"system": system, "prompt": prompt, "max_tokens": max_tokens})
        return "やった、テスト全部通ったよ。"


class FakeSTT(FakeBackend):
    def __init__(self, **kwargs):
        super().__init__(name="stt", model="fake/stt", **kwargs)
        self.calls = []

    def transcribe(self, path):
        self.calls.append(path.read_bytes())
        return "テスト全部通ったよ。"


class FakeTTS(FakeBackend):
    def __init__(self, caption=("フェイクの声。", "config"), sampler=None, **kwargs):
        super().__init__(name="tts", model="fake/tts", **kwargs)
        self.calls = []
        self._caption = caption
        # /health が申告する「いま渡しているサンプラー」。既定は1項目だけ入れて、
        # 「None を落とした結果」であることをテスト側から見えるようにしてある
        self._sampler = {"cfg_scale_speaker": 3.0} if sampler is None else sampler
        self.profile = None
        self.anchor_text = "候補に読ませる文です。"
        self.sample_rate = 48000
        # 合成しながら渡す波形と、合成しながら渡した回数
        self.waves = [np.full(4800, 0.1, np.float32)]
        self.streamed = 0

    def resolve_caption(self, override=None):
        if override is not None and override.strip():
            return override.strip(), "request"
        return self._caption

    def resolve_sampler(self, override=None):
        merged = dict(self._sampler)
        if override:
            merged.update(override)
        return merged

    def describe_profile(self):
        return self.profile

    def resolve_audio(self, relative):
        from pathlib import Path

        from pairvoice.tts import AudioNotFound

        if ".." in relative:
            raise AudioNotFound(relative)
        return Path("/data") / relative

    def speaker_vector(self, path):
        self.calls.append({"speaker_vector": path})
        return [0.5, -0.5]

    # 合成した音がこもっているか（band_limited が返す値）
    muffled = False

    def band_limited(self, path):
        return self.muffled

    def mix_tokens(self, mix, unmuffle=0.0):
        self.calls.append({"mix_tokens": mix, **({"unmuffle": unmuffle} if unmuffle else {})})
        return np.full((3, 2), 0.5, np.float32), False

    def speaker_tokens(self, samples):
        """1秒に6トークン、大きさと何本目かの2次元。"""
        self.calls.append({"speaker_tokens": len(samples)})
        count = max(1, len(samples) // 8000)
        level = float(np.abs(samples).mean())
        return np.array([[level, i] for i in range(count)], np.float32)

    # こもりの向きを同梱しているか（data_api の can_unmuffle）
    can_unmuffle = True

    def speak(
        self,
        text,
        caption=None,
        sampler=None,
        design=False,
        profile_id=None,
        mix=None,
        style=None,
        unmuffle=0.0,
        sref_tokens=None,
    ):
        from pathlib import Path

        from pairvoice.tts import SpeechResult

        self.calls.append(
            {
                "text": text,
                "caption": caption,
                "sampler": sampler,
                "design": design,
                "profile_id": profile_id,
                # 2択で絞り込むときだけ載せる（ほかの試験の期待値を mix: None で埋めない）
                **({"mix": mix} if mix is not None else {}),
                **({"style": style} if style is not None else {}),
                **({"unmuffle": unmuffle} if unmuffle else {}),
            }
        )
        return SpeechResult(
            path=Path("/tmp/pairvoice/generations/x.wav"),
            relative_path="generations/x.wav",
            duration=1.5,
            peak_memory_gb=999,
        )

    def speak_sentences(self, text, caption=None, profile_id=None, style=None):
        # 文に分けるのは本物の役目。偽物は全文を1文として返す
        yield self.speak(text, caption, None, False, profile_id, None, style)

    def speak_streaming(self, text, caption, profile_id, style, emit):
        self.streamed += 1
        result = self.speak(text, caption, None, False, profile_id, None, style)
        for wave in self.waves:
            emit(wave)
        return result

    def join(self, parts):
        return parts[0]


@pytest.fixture(autouse=True)
def isolated_data_root(tmp_path, monkeypatch):
    # maintain() が合成音声を掃除するので、本物のデータの置き場所に触らせない
    monkeypatch.setenv("PAIRVOICE_DATA_ROOT", str(tmp_path))


def make_engine(
    *,
    probe=None,
    mute_config=None,
    llm=None,
    tts=None,
    stt=None,
    curate=None,
    split_sentences=False,
    playback=None,
):
    config = Config(
        llm=LLMConfig(model="fake/llm", idle_unload_seconds=60, load_timeout_seconds=1),
        tts=TTSConfig(
            model="fake/tts",
            idle_unload_seconds=60,
            load_timeout_seconds=1,
            split_sentences=split_sentences,
        ),
        mute=mute_config or MuteConfig(auto_microphone=True),
        playback=playback or PlaybackConfig(),
    )
    return Engine(
        config=config,
        llm_backend=llm or FakeLLM(),
        tts_backend=tts or FakeTTS(),
        stt_backend=stt or FakeSTT(),
        curate_backend=curate or FakeCurate(),
        mute=MuteController(config.mute, probe or FakeProbe()),
    )


async def test_summarize_loads_and_returns_text():
    llm = FakeLLM()
    engine = make_engine(llm=llm)

    text = await engine.summarize(system="ルール", prompt="作業ログ")

    assert text == "やった、テスト全部通ったよ。"
    assert llm.load_calls == 1
    assert llm.calls[0]["system"] == "ルール"


async def test_summarize_refuses_when_muted():
    engine = make_engine(probe=FakeProbe(microphone=True))

    with pytest.raises(MutedError) as error:
        await engine.summarize(system="s", prompt="p", respect_mute=True)

    assert error.value.reason == "microphone"


async def test_speak_refuses_when_muted():
    engine = make_engine(probe=FakeProbe(microphone=True))

    with pytest.raises(MutedError):
        await engine.speak("テスト")


async def test_synthesize_ignores_mute():
    tts = FakeTTS()
    engine = make_engine(probe=FakeProbe(microphone=True), tts=tts)

    result = await engine.synthesize("テスト")

    assert result.relative_path == "generations/x.wav"
    assert len(tts.calls) == 1


async def test_speak_can_bypass_mute():
    tts = FakeTTS()
    engine = make_engine(probe=FakeProbe(microphone=True), tts=tts)

    result = await engine.speak("テスト", bypass_mute=True)

    assert result.relative_path == "generations/x.wav"
    assert tts.calls == [
        {"text": "テスト", "caption": None, "sampler": None, "design": False, "profile_id": None}
    ]


async def test_summarize_ignores_mute_unless_asked():
    engine = make_engine(probe=FakeProbe(microphone=True))

    assert await engine.summarize(system="s", prompt="p")


async def test_summarize_that_is_not_droppable_survives_a_later_request():
    # 評価の要約は、後から来た読み上げの要約に追い越されても捨てられない
    llm = FakeLLM(load_delay=0.15)
    engine = make_engine(llm=llm)

    blocker = asyncio.create_task(engine.summarize(system="s", prompt="1"))
    await asyncio.sleep(0.03)
    evaluated = asyncio.create_task(engine.summarize(system="s", prompt="2", droppable=False))
    await asyncio.sleep(0.03)
    later = asyncio.create_task(engine.summarize(system="s", prompt="3"))

    results = await gather_results([blocker, evaluated, later])

    assert not any(isinstance(r, Exception) for r in results)
    assert [c["prompt"] for c in llm.calls] == ["1", "2", "3"]


async def test_summarize_rechecks_mute_after_waiting_in_queue():
    # summarize() の投入前チェックは、ミュートが有効化される前に通ってしまうことがある。先行の遅い呼び出しでキューを塞ぎ、待っている間にマイクを
    # 有効化すると、キューを抜けた瞬間の再判定で MutedError になるべき。
    probe = FakeProbe()
    llm = FakeLLM(load_delay=0.15)
    engine = make_engine(probe=probe, llm=llm)

    first_task = asyncio.create_task(engine.summarize(system="s", prompt="1"))
    await asyncio.sleep(0.03)  # first がロードを開始しキューを塞ぐのを待つ
    second_task = asyncio.create_task(engine.summarize(system="s", prompt="2", respect_mute=True))
    await asyncio.sleep(0.03)  # second が投入前チェックを通過し待機に入るのを待つ
    probe.microphone = True

    first_result, second_result = await gather_results([first_task, second_task])

    assert first_result == "やった、テスト全部通ったよ。"
    assert isinstance(second_result, MutedError)
    assert second_result.reason == "microphone"


async def test_speak_rechecks_mute_after_waiting_in_queue():
    # speak 版。音声は droppable ではないので、
    # 追い越されずに実行はされるが、それでもキューを抜けた時点でミュートが
    # 有効なら鳴らしてはいけない。
    probe = FakeProbe()
    tts = FakeTTS(load_delay=0.15)
    engine = make_engine(probe=probe, tts=tts)

    first_task = asyncio.create_task(engine.synthesize("先行"))
    await asyncio.sleep(0.03)
    second_task = asyncio.create_task(engine.speak("後発"))
    await asyncio.sleep(0.03)
    probe.microphone = True

    first_result, second_result = await gather_results([first_task, second_task])

    assert first_result.relative_path == "generations/x.wav"
    assert isinstance(second_result, MutedError)
    assert second_result.reason == "microphone"


async def test_summarize_waits_for_a_short_sound_to_end():
    probe = FakeProbe(output=True)
    engine = make_engine(probe=probe, mute_config=MuteConfig(audio_output_wait_seconds=2))

    async def notification_ends():
        await asyncio.sleep(0.2)
        probe.output = False

    stopper = asyncio.create_task(notification_ends())
    text = await engine.summarize(system="s", prompt="p")
    await stopper

    assert text == "やった、テスト全部通ったよ。"


async def test_speak_refuses_while_other_audio_keeps_playing():
    engine = make_engine(
        probe=FakeProbe(output=True), mute_config=MuteConfig(audio_output_wait_seconds=0)
    )

    with pytest.raises(MutedError) as error:
        await engine.speak("テスト")

    assert error.value.reason == "audio_output"


async def test_in_queue_check_does_not_look_at_other_audio():
    # キューの中で音が止むのを待つと Runner を塞ぐ。音は再生の直前にフックが確かめる
    probe = FakeProbe()
    tts = FakeTTS(load_delay=0.15)
    engine = make_engine(probe=probe, tts=tts)

    first_task = asyncio.create_task(engine.synthesize("先行"))
    await asyncio.sleep(0.03)
    second_task = asyncio.create_task(engine.speak("後発"))
    await asyncio.sleep(0.03)
    probe.output = True

    _, second_result = await gather_results([first_task, second_task])

    assert second_result.relative_path == "generations/x.wav"


async def test_warmup_loads_models_sequentially_through_the_queue():
    # warmup() はグローバルな直列キューを経由するので、
    # llm のロード中に tts のロードが並行して始まってはいけない。
    llm = FakeLLM(load_delay=0.08)
    tts = FakeTTS(load_delay=0.08)
    engine = make_engine(llm=llm, tts=tts)

    warmup_task = asyncio.create_task(engine.warmup())
    await asyncio.sleep(0.03)  # llm はまだロード中のはず

    assert llm.load_calls == 1
    assert tts.load_calls == 0  # 並行していれば同時に1になっているはず

    result = await warmup_task

    assert sorted(result["started"]) == ["llm", "tts"]
    assert tts.load_calls == 1


async def test_waiting_summary_is_superseded_but_speech_is_not():
    # 要約2件がキューで待つ間、先行の読み上げに TTS のロードで Runner を塞がせておく。
    # 塞いでいないと、遅いマシンでは1件目の要約が待たずに走り、捨てられる要約が無くなる
    tts = FakeTTS(load_delay=0.15)
    engine = make_engine(tts=tts)

    slow = asyncio.create_task(engine.synthesize("ゆっくり"))
    await asyncio.sleep(0.03)
    first = asyncio.create_task(engine.summarize(system="s", prompt="1"))
    await asyncio.sleep(0.03)
    second = asyncio.create_task(engine.summarize(system="s", prompt="2"))
    third = asyncio.create_task(engine.synthesize("捨てられない"))

    results = await gather_results([slow, first, second, third])

    superseded = [r for r in results if isinstance(r, Superseded)]
    # <= 1 だと superseded が0件でも通ってしまい、summarize が droppable でなくなる
    # 退行を検出できない。ちょうど1件を求める
    assert len(superseded) == 1
    assert not any(isinstance(r, Exception) and not isinstance(r, Superseded) for r in results)


async def test_warmup_separates_started_and_already():
    engine = make_engine()

    first = await engine.warmup()
    second = await engine.warmup()

    assert sorted(first["started"]) == ["llm", "tts"]
    assert first["already"] == []
    assert second["started"] == []
    assert sorted(second["already"]) == ["llm", "tts"]


async def test_warmup_does_not_hold_the_queue_while_downloading():
    # ダウンロード中に Runner を塞ぐと、待たずに断るはずのフックの要約が後ろで待たされる
    llm = FakeLLM(downloaded=False, download_delay=0.3)
    engine = make_engine(llm=llm)

    warmup_task = asyncio.create_task(engine.warmup())
    await asyncio.sleep(0.05)
    started = time.monotonic()
    with pytest.raises(ModelUnavailable) as error:
        await engine.summarize(system="s", prompt="p", wait_download=False)

    assert error.value.code == "model_downloading"
    assert time.monotonic() - started < 0.1
    result = await warmup_task
    assert sorted(result["started"]) == ["llm", "tts"]
    assert llm.download_calls == 1
    assert llm.load_calls == 1


async def test_waiting_for_a_download_does_not_hold_the_queue():
    # 要約が初回のダウンロードを待つ間も、別のモデルの合成は先に進める
    llm = FakeLLM(downloaded=False, download_delay=0.3)
    engine = make_engine(llm=llm)

    summary = asyncio.create_task(engine.summarize(system="s", prompt="p"))
    await asyncio.sleep(0.05)
    started = time.monotonic()
    await engine.synthesize("先に進む")

    assert time.monotonic() - started < 0.2
    assert await summary == "やった、テスト全部通ったよ。"
    assert llm.download_calls == 1


async def test_warmup_reports_a_failed_download_without_retrying_it():
    class FailingDownload(FakeLLM):
        def download(self):
            self.download_calls += 1
            raise RuntimeError("network down")

    llm = FailingDownload(downloaded=False)
    tts = FakeTTS()
    engine = make_engine(llm=llm, tts=tts)

    result = await engine.warmup()

    assert result["started"] == ["tts"]
    assert llm.download_calls == 1
    assert engine.health()["llm"]["state"] == "failed"


async def test_warmup_respecting_mute_loads_nothing_while_muted():
    llm = FakeLLM()
    engine = make_engine(llm=llm, probe=FakeProbe(microphone=True))

    with pytest.raises(MutedError) as error:
        await engine.warmup(respect_mute=True)

    assert error.value.reason == "microphone"
    assert llm.load_calls == 0


async def test_warmup_respecting_mute_ignores_other_audio():
    # ほかのアプリの音は鳴り止むので、読み込みを見送る理由にしない
    engine = make_engine(
        probe=FakeProbe(output=True), mute_config=MuteConfig(audio_output_wait_seconds=0)
    )

    result = await engine.warmup(respect_mute=True)

    assert sorted(result["started"]) == ["llm", "tts"]


async def test_health_reports_states_and_mute_reason():
    engine = make_engine(probe=FakeProbe(microphone=True))

    health = engine.health()

    assert health["ok"] is True
    assert health["llm"]["state"] == "unloaded"
    assert health["tts"]["state"] == "unloaded"
    assert health["mute"] == {
        "active": True,
        "reason": "microphone",
        "until": None,
        "processes": ["fake"],
    }
    assert health["queue"] == {"running": 0, "waiting": 0}
    assert health["dropped_recent"] == 0
    assert health["config_stale"] is False


async def test_health_last_used_is_iso_after_use():
    engine = make_engine()
    await engine.summarize(system="s", prompt="p")

    health = engine.health()

    assert health["llm"]["state"] == "loaded"
    assert health["llm"]["last_used"] is not None
    assert "T" in health["llm"]["last_used"]


async def test_health_reports_misconfigured_without_loading():
    # 参照音声が無い等の preflight 問題は、ロードを試みなくても
    # health() の時点で見えていなければならない。
    tts = FakeTTS(preflight_problem="ref_audio_missing")
    engine = make_engine(tts=tts)

    health = engine.health()

    assert health["tts"]["state"] == "misconfigured"
    assert health["tts"]["detail"] == "ref_audio_missing"
    assert tts.load_calls == 0


async def test_health_recovers_from_misconfigured_when_problem_clears():
    # 参照音声を後から設置したら、再起動なしで health() が
    # unloaded に戻る（自己回復）こと。
    tts = FakeTTS(preflight_problem="ref_audio_missing")
    engine = make_engine(tts=tts)
    assert engine.health()["tts"]["state"] == "misconfigured"

    tts.preflight_problem = None
    health = engine.health()

    assert health["tts"]["state"] == "unloaded"
    assert health["tts"]["detail"] == ""


async def test_health_does_not_reevaluate_loaded_model():
    # LOADED はロード経路が所有する状態なので、health() が
    # preflight() を再評価して misconfigured に書き換えてはいけない。
    tts = FakeTTS()
    engine = make_engine(tts=tts)
    await engine.synthesize("先行")  # tts を load 済みにする

    tts.preflight_problem = "ref_audio_missing"
    health = engine.health()

    assert health["tts"]["state"] == "loaded"


async def test_maintain_unloads_idle_models():
    llm = FakeLLM()
    engine = make_engine(llm=llm)
    await engine.summarize(system="s", prompt="p")
    engine._llm._idle_unload_seconds = 0  # 即座にアイドル扱いにする

    await engine.maintain()

    assert llm.unload_calls == 1
    assert engine.health()["llm"]["state"] == "unloaded"


async def test_maintain_prunes_old_generations_once_a_day(tmp_path):
    engine = make_engine()
    output = engine._config.tts.output_dir
    output.mkdir(parents=True)
    # tts.speak() が付ける名前（uuid4）でないと掃除の対象にならない
    old = output / f"{uuid.uuid4()}.wav"
    old.write_bytes(b"")
    eight_days_ago = time.time() - 8 * 86400
    os.utime(old, (eight_days_ago, eight_days_ago))

    await engine.maintain()
    assert not old.exists()

    # 次の掃除は1日後まで来ない
    old.write_bytes(b"")
    os.utime(old, (eight_days_ago, eight_days_ago))
    await engine.maintain()
    assert old.exists()


async def test_stop_cancels_background_tasks():
    engine = make_engine()

    await engine.start()
    tasks = list(engine._tasks)
    await engine.stop()

    assert engine._tasks == []
    assert all(task.done() for task in tasks)


async def test_maintain_loop_survives_exception_and_keeps_running(monkeypatch, caplog):
    # maintain() が例外を投げても _maintain_loop は死なず、
    # warning を出して次の周回でまた maintain() を呼び続けること。
    monkeypatch.setattr(lifecycle_module, "MAINTENANCE_INTERVAL_SECONDS", 0.01)
    engine = make_engine()

    calls = []
    original_maintain = engine.maintain

    async def flaky_maintain():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")
        await original_maintain()

    engine.maintain = flaky_maintain

    with caplog.at_level(logging.WARNING):
        await engine.start()
        await asyncio.sleep(0.05)
        await engine.stop()

    assert len(calls) >= 2
    assert any("maintain" in record.message for record in caplog.records)


async def test_speak_passes_caption_override_to_backend():
    tts = FakeTTS()
    engine = make_engine(tts=tts)

    await engine.synthesize("テスト", caption="試している声。")

    assert tts.calls == [
        {
            "text": "テスト",
            "caption": "試している声。",
            "sampler": None,
            "design": False,
            "profile_id": None,
        }
    ]


async def test_speak_forwards_design_flag_to_backend():
    tts = FakeTTS()
    engine = make_engine(tts=tts)

    await engine.synthesize("候補", caption="試す声。", design=True)

    assert tts.calls == [
        {"text": "候補", "caption": "試す声。", "sampler": None, "design": True, "profile_id": None}
    ]


async def test_speak_forwards_sampler_override_to_backend():
    tts = FakeTTS()
    engine = make_engine(tts=tts)

    await engine.synthesize("テスト", sampler={"num_steps": 60})

    assert tts.calls == [
        {
            "text": "テスト",
            "caption": None,
            "sampler": {"num_steps": 60},
            "design": False,
            "profile_id": None,
        }
    ]


class ThreadRecordingLLM(FakeLLM):
    """MLX を触る処理がどのスレッドで走ったかを記録する。"""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.threads = {}

    def load(self):
        self.threads["llm.load"] = threading.get_ident()
        super().load()

    def unload(self):
        self.threads["llm.unload"] = threading.get_ident()
        super().unload()

    def generate(self, system, prompt, max_tokens=None):
        self.threads["llm.generate"] = threading.get_ident()
        return super().generate(system, prompt, max_tokens)


class ThreadRecordingTTS(FakeTTS):
    def __init__(self, threads, **kwargs):
        super().__init__(**kwargs)
        self.threads = threads

    def load(self):
        self.threads["tts.load"] = threading.get_ident()
        super().load()

    def speak(
        self,
        text,
        caption=None,
        sampler=None,
        design=False,
        profile_id=None,
        mix=None,
        style=None,
        unmuffle=0.0,
        sref_tokens=None,
    ):
        self.threads["tts.speak"] = threading.get_ident()
        return super().speak(
            text, caption, sampler, design, profile_id, mix, style, unmuffle, sref_tokens
        )


async def test_mlx_work_runs_on_one_dedicated_thread():
    # MLX のストリームはスレッドごとに持たれる。モデルを読み込んだスレッドと別の
    # スレッドで生成すると「There is no Stream(gpu, N) in current thread」で落ちる
    llm = ThreadRecordingLLM()
    tts = ThreadRecordingTTS(llm.threads)
    engine = make_engine(llm=llm, tts=tts)

    # 既定のスレッドプールは複数のワーカーを持つ。並べて投げても同じ1本に集まること
    await asyncio.gather(*(asyncio.to_thread(time.sleep, 0.01) for _ in range(8)))
    await engine.summarize(system="s", prompt="p")
    await engine.synthesize("テスト")
    await engine.speak("合成しながら鳴らす")
    await engine.summarize(system="s", prompt="p2")
    engine._llm._idle_unload_seconds = -1
    assert await engine._llm.unload_if_idle()

    assert set(llm.threads) == {"llm.load", "llm.generate", "llm.unload", "tts.load", "tts.speak"}
    assert len(set(llm.threads.values())) == 1
    assert threading.get_ident() not in llm.threads.values()


class SentenceTTS(FakeTTS):
    """文ごとに返す偽物。次の文を合成する前に、前の文が再生の列に積まれているかを記録する。"""

    def __init__(self, stop_at=None, **kwargs):
        super().__init__(**kwargs)
        self.engine: Engine | None = None
        self.queued_before = []
        # この番号の文を合成している最中に「止める」が押される
        self.stop_at = stop_at

    def speak_sentences(self, text, caption=None, profile_id=None, style=None):
        from pathlib import Path

        from pairvoice.tts import SpeechResult

        for index in range(text.count("。")):
            assert self.engine is not None
            self.queued_before.append(self.engine.player.describe()["waiting"])
            if index == self.stop_at:
                self.engine.player.stop()
            yield SpeechResult(
                path=Path(f"/tmp/pairvoice/generations/{index}.wav"),
                relative_path=f"generations/{index}.wav",
                duration=1.0,
                peak_memory_gb=None,
            )

    def join(self, parts):
        from dataclasses import replace

        return replace(parts[0], relative_path="generations/joined.wav", duration=len(parts))


def make_sentence_engine(stop_at=None):
    tts = SentenceTTS(stop_at=stop_at)
    tts.engine = make_engine(tts=tts, split_sentences=True)
    return tts.engine, tts


async def test_speak_queues_each_sentence_as_soon_as_it_is_made():
    engine, tts = make_sentence_engine()

    result = await engine.speak("一つ目。二つ目。三つ目。")

    # 2文目を合成し始める時点で、1文目はもう再生の列にある
    assert tts.queued_before == [0, 1, 2]
    assert engine.player.describe()["waiting"] == 3
    assert result.relative_path == "generations/joined.wav"
    assert result.duration == 3


async def test_speak_stopped_midway_queues_no_later_sentences():
    engine, _ = make_sentence_engine(stop_at=1)

    await engine.speak("一つ目。二つ目。")

    assert engine.player.describe()["waiting"] == 0


@pytest.fixture
def outputs(monkeypatch):
    """合成しながら鳴らすときに開いた出力（音は出さない）。"""
    opened = []

    class Recording(InstantOutput):
        def __init__(self, sample_rate):
            super().__init__(sample_rate)
            opened.append(self)

    monkeypatch.setattr(player_module, "_EngineOutput", Recording)
    return opened


async def test_speak_plays_the_waves_while_synthesizing(outputs, caplog):
    tts = FakeTTS()
    tts.waves = [np.full(24000, 0.1, np.float32), np.full(24000, 0.2, np.float32)]
    engine = make_engine(tts=tts, playback=PlaybackConfig(spatial="off", volume=0.5))
    playing = asyncio.create_task(engine.player.run())
    try:
        with caplog.at_level(logging.INFO, logger="pairvoice.lifecycle"):
            result = await engine.speak("テスト")
        await wait_until(lambda: outputs and outputs[0].stopped)
    finally:
        playing.cancel()

    assert result.relative_path == "generations/x.wav"
    assert tts.streamed == 1
    (output,) = outputs
    assert output.sample_rate == 48000
    assert output.volumes[0] == 0.5
    # 渡した波形が、渡した順に2ch で積まれる（最後は末尾の無音）
    assert [pcm.shape for pcm in output.scheduled[:2]] == [(24000, 2), (24000, 2)]
    assert [float(pcm[0, 1]) for pcm in output.scheduled[:2]] == [
        np.float32(0.1),
        np.float32(0.2),
    ]
    assert "合成しながら鳴らしました" in caplog.text


async def test_speak_adds_the_room_to_the_waves_as_they_come(outputs):
    tts = FakeTTS()
    engine = make_engine(tts=tts)
    playing = asyncio.create_task(engine.player.run())
    try:
        await engine.speak("テスト")
        await wait_until(lambda: outputs and outputs[0].stopped)
    finally:
        playing.cancel()

    # 頭の外で鳴らす（既定）: 左右で違う音になり、波形の後ろに響きが続く
    first, tail = outputs[0].scheduled[:2]
    assert first.shape == (4800, 2)
    assert not np.array_equal(first[:, 0], first[:, 1])
    assert len(tail) > 0
    assert np.abs(tail).max() > 0


async def test_speak_stops_what_it_played_when_synthesis_fails(outputs):
    started = threading.Event()

    class FailingTTS(FakeTTS):
        def speak_streaming(self, text, caption, profile_id, style, emit):
            emit(np.full(48000, 0.1, np.float32))
            # 鳴らし始めるのを待ってから失敗する
            started.wait(2)
            raise RuntimeError("generation failed")

    engine = make_engine(tts=FailingTTS(), playback=PlaybackConfig(spatial="off"))
    playing = asyncio.create_task(engine.player.run())
    try:
        speaking = asyncio.create_task(engine.speak("テスト"))
        await wait_until(lambda: outputs and outputs[0].scheduled)
        started.set()
        with pytest.raises(RuntimeError, match="generation failed"):
            await speaking
        await wait_until(lambda: outputs[0].stopped)
    finally:
        started.set()
        playing.cancel()

    assert engine.player.describe() == {"playing": False, "waiting": 0}


async def test_speak_stopped_during_synthesis_plays_nothing(outputs):
    class StoppedTTS(FakeTTS):
        engine: Engine | None = None

        def speak_streaming(self, text, caption, profile_id, style, emit):
            assert self.engine is not None
            self.engine.player.stop()
            return super().speak_streaming(text, caption, profile_id, style, emit)

    tts = StoppedTTS()
    engine = tts.engine = make_engine(tts=tts)

    result = await engine.speak("テスト")

    # 合成は終わらせて wav を返すが、鳴らさない
    assert result.relative_path == "generations/x.wav"
    assert engine.player.describe()["waiting"] == 0


@pytest.mark.parametrize(
    ("playback", "split_sentences"),
    [
        (PlaybackConfig(streaming=False), False),
        # 耳元で動かすのは、通る道を全体の長さから決める
        (PlaybackConfig(spatial="orbit"), False),
        # 文ごとに合成する設定は、できた文から鳴らす
        (PlaybackConfig(), True),
    ],
)
async def test_speak_waits_for_synthesis_when_it_cannot_stream(playback, split_sentences):
    tts = FakeTTS()
    engine = make_engine(tts=tts, playback=playback, split_sentences=split_sentences)

    await engine.speak("テスト")

    assert tts.streamed == 0
    assert engine.player.describe()["waiting"] == 1
    assert engine.health()["playback"]["streaming"] is False


async def test_health_reports_whether_speech_streams():
    engine = make_engine()

    assert engine.health()["playback"] == {"playing": False, "waiting": 0, "streaming": True}


async def test_transcribe_loads_once_and_ignores_mute(tmp_path):
    stt = FakeSTT()
    engine = make_engine(stt=stt, probe=FakeProbe(microphone=True))
    audio = tmp_path / "a.wav"
    audio.write_bytes(b"wav")

    first = await engine.transcribe(audio)
    await engine.transcribe(audio)

    assert first == "テスト全部通ったよ。"
    assert stt.load_calls == 1
    assert engine.health()["stt"]["state"] == "loaded"


@needs_ffmpeg
async def test_curate_queues_each_chunk_and_ignores_mute(tmp_path):
    curate = FakeCurate()
    engine = make_engine(curate=curate, probe=FakeProbe(microphone=True))
    audio = tmp_path / "a.wav"
    # 話者分離の1チャンク（60 秒）より長い素材
    write_mono(audio, synth([(1 + 7 * k, 7 + 7 * k, 0.5, 220) for k in range(10)], 16000), 16000)

    analysis = await engine.curate_analyze([("a.wav", audio)], tmp_path)
    outcome = await engine.curate_render(analysis, None)

    # 6 秒の区間を TARGET_SECONDS に届くまで（4つ）選ぶ。頭と末尾は静かな所へ寄せて伸びる
    assert outcome.report["seconds"] == pytest.approx(4 * (6 + 2 * EDGE_PAD_SECONDS), abs=0.3)
    assert curate.load_calls == 1
    assert curate.diarize_calls == 2
    assert engine.health()["curate"]["state"] == "loaded"
    assert curate.dereverb_calls == 0


@needs_ffmpeg
async def test_curate_dereverbs_in_chunks_when_configured(tmp_path):
    curate = FakeCurate(dereverbs=True)
    engine = make_engine(curate=curate)
    audio = tmp_path / "a.wav"
    write_mono(audio, synth([(1 + 7 * k, 7 + 7 * k, 0.5, 220) for k in range(10)], 16000), 16000)

    analysis = await engine.curate_analyze([("a.wav", audio)], tmp_path)
    outcome = await engine.curate_render(analysis, None)

    # 8 秒ずつ、半分重ねて列に並べる
    samples = len(outcome.samples) * DEREVERB_RATE // outcome.sample_rate
    assert curate.dereverb_calls == samples // (DEREVERB_CHUNK // 2) + 2
