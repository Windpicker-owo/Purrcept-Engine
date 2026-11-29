"""以隔离权威库验证筛选交接、失败恢复和会话安装的真实事务。"""

import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from purrcept_core.models import ConversationCheckpoint, ConversationState, Message, ReminderState

from purrcept_engine.domain.context.checkpoints import decode_checkpoint, encode_checkpoint
from purrcept_engine.domain.inputs.models import InputContext, InputSource, InputSubmission
from purrcept_engine.domain.subject.models import InputProcessing
from purrcept_engine.errors import SessionVersionChanged, StorageError
from purrcept_engine.infrastructure.sqlite.store import PeerAdmission, Store


def submission(native_id: str, *, wake: bool = False, text: str = "原始材料") -> InputSubmission:
    """独立来源身份保持可重放，接收时间变化不改变发生事实。"""
    now = datetime(2026, 10, 13, tzinfo=UTC)
    return InputSubmission(
        InputSource("test", "account", "room", "message", native_id),
        text,
        now,
        now,
        context=InputContext(minimum_wake=wake),
    )


async def test_only_idle_version_change_can_be_reprepared(tmp_path: Path) -> None:
    """版本过期未写入轮次；已有在途轮次仍明确拒绝，存储线程继续可用。"""
    store = await Store.open(tmp_path / "claim.sqlite3")
    try:
        seed = await store.begin_turn("seed", "foreground", 0, 1, ())
        checkpoint = ConversationCheckpoint(
            ConversationState(
                (Message.user("旧输入"), Message.assistant("已完成")),
                turn_index=1,
                turn_boundaries=(2,),
            ),
            ReminderState(),
        )
        await store.finish_turn(seed, "succeeded", checkpoint_json=encode_checkpoint(checkpoint))
        with pytest.raises(SessionVersionChanged):
            await store.begin_turn("stale", "foreground", 0, 2, ())
        assert await store.get_turn("stale") is None
        assert (await store.get_session("foreground")).active_turn is None

        active = await store.begin_turn("active", "foreground", 1, 2, ())
        with pytest.raises(StorageError) as busy:
            await store.begin_turn("overlap", "foreground", 0, 3, ())
        assert not isinstance(busy.value, SessionVersionChanged)
        assert busy.value.code == "session_conflict"
        assert await store.get_turn("overlap") is None
        assert (await store.get_session("foreground")).active_turn == "active"
        await store.finish_turn(active, "cancelled", error_json='{"error_type":"CancelledError"}')
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_wake_snapshot_takes_whole_inbox_but_not_later_inputs(tmp_path: Path) -> None:
    """最高级统一原则：唤醒级刺激把未判断、判断中和 observe 积压一起带走。"""
    store = await Store.open(tmp_path / "state.sqlite3")
    try:
        observed = await store.admit(submission("observed"))
        state = await store.input_processing(observed.input_id)
        assert state is not None and await store.submit_inputs((state,), minimum_wake=False)
        state = await store.input_processing(observed.input_id)
        assert state is not None and await store.decide_inputs((state,), "observe", "积累")
        assessing = await store.admit(submission("assessing"))
        state = await store.input_processing(assessing.input_id)
        assert state is not None and await store.submit_inputs((state,), minimum_wake=False)
        cached = await store.admit(submission("cached"))
        assert not await store.take_foreground_inputs()

        high = await store.admit(submission("high", wake=True))
        records = await store.take_foreground_inputs()
        assert tuple(record.input_id for record in records) == (
            observed.input_id,
            assessing.input_id,
            cached.input_id,
            high.input_id,
        )
        assert not await store.take_foreground_inputs()
        ids = tuple(record.input_id for record in records)
        turn = await store.begin_turn("turn", "foreground", 0, 1, ids)
        later = await store.admit(submission("later"))
        await store.finish_turn(turn, "cancelled", error_json='{"error_type":"CancelledError"}')
        assert (await store.failed_turns("foreground"))[0].input_ids == ids
        assert {record.input_id for record in await store.pending()} == {later.input_id}
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_running_turn_absorbs_inbox_only_after_wake(tmp_path: Path) -> None:
    """中途并入与空闲取批同触发条件；结案后的迟到轮询不改变状态。"""
    store = await Store.open(tmp_path / "state.sqlite3")
    try:
        first = await store.admit(submission("first", wake=True))
        taken = await store.take_foreground_inputs()
        turn = await store.begin_turn("turn", "foreground", 0, 1, (taken[0].input_id,))
        ordinary = await store.admit(submission("ordinary"))
        assert not await store.absorb_turn_inputs("turn")
        state = await store.input_processing(ordinary.input_id)
        assert state is not None and state.stage == "attention"

        high = await store.admit(submission("high", wake=True))
        absorbed = await store.absorb_turn_inputs("turn")
        assert tuple(record.input_id for record in absorbed) == (ordinary.input_id, high.input_id)
        actual = await store.get_turn("turn")
        assert actual is not None
        assert actual.input_ids == (first.input_id, ordinary.input_id, high.input_id)
        for identity in (ordinary.input_id, high.input_id):
            state = await store.input_processing(identity)
            assert state is not None and state.stage == "processing"

        checkpoint = ConversationCheckpoint(
            ConversationState(
                (Message.user("初始"), Message.user("中途"), Message.assistant("完成")),
                turn_index=1,
                turn_boundaries=(3,),
            ),
            ReminderState(),
        )
        await store.finish_turn(turn, "succeeded", checkpoint_json=encode_checkpoint(checkpoint))
        assert await store.pending() == ()
        await store.admit(submission("after", wake=True))
        assert not await store.absorb_turn_inputs("turn")
        with pytest.raises(StorageError):
            await store.absorb_turn_inputs("missing")
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_failed_turn_releases_only_unanswered_absorbed_inputs(tmp_path: Path) -> None:
    """模型从未回应的中途输入带唤醒意图回到收件箱；初始输入不能被释放。"""
    store = await Store.open(tmp_path / "state.sqlite3")
    try:
        first = await store.admit(submission("first", wake=True))
        await store.take_foreground_inputs()
        turn = await store.begin_turn("turn", "foreground", 0, 1, (first.input_id,))
        seen = await store.admit(submission("seen", wake=True))
        await store.absorb_turn_inputs("turn")
        unseen = await store.admit(submission("unseen", wake=True))
        await store.absorb_turn_inputs("turn")
        with pytest.raises(StorageError):
            await store.finish_turn(
                turn,
                "cancelled",
                error_json='{"error_type":"CancelledError"}',
                released_inputs=(first.input_id,),
            )
        await store.finish_turn(
            turn,
            "cancelled",
            error_json='{"error_type":"CancelledError"}',
            released_inputs=(unseen.input_id,),
        )
        failed = await store.failed_turns("foreground")
        assert failed[0].input_ids == (first.input_id, seen.input_id)
        state = await store.input_processing(unseen.input_id)
        assert state is not None and state.stage == "foreground"
        assert tuple(record.input_id for record in await store.take_foreground_inputs()) == (
            unseen.input_id,
        )
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_complete_turn_installs_checkpoint_and_input_state_together(tmp_path: Path) -> None:
    store = await Store.open(tmp_path / "engine.sqlite3")
    admitted = await store.admit(submission("one", wake=True))
    turn = await store.begin_turn("turn", "foreground", 0, 1, (admitted.input_id,))
    checkpoint = ConversationCheckpoint(
        ConversationState(
            (Message.user("原始材料"), Message.assistant("内部结果")),
            turn_index=1,
            turn_boundaries=(2,),
        ),
        ReminderState(),
    )
    committed = await store.finish_turn(
        turn, "succeeded", checkpoint_json=encode_checkpoint(checkpoint)
    )
    assert committed.version == 1 and committed.active_turn is None
    assert committed.checkpoint_json is not None
    assert decode_checkpoint(committed.checkpoint_json) == checkpoint
    assert await store.pending() == ()
    item = await store.input_processing(admitted.input_id)
    assert item is not None and item.stage == "processed"
    original = await store.get_input(admitted.input_id)
    assert original is not None and original.text == "原始材料"
    with pytest.raises(StorageError, match="版本"):
        await store.finish_turn(turn, "failed", error_json='{"error_type":"late"}')
    assert (await store.get_session("foreground")) == committed
    await store.close()


@pytest.mark.asyncio
async def test_restart_retains_failed_experience_without_replaying_original(tmp_path: Path) -> None:
    path = tmp_path / "engine.sqlite3"
    store = await Store.open(path)
    admitted = await store.admit(submission("one", wake=True))
    await store.begin_turn("crashed", "foreground", 0, 1, (admitted.input_id,))
    await store.close()

    store = await Store.open(path)
    failures = await store.failed_turns("foreground")
    assert len(failures) == 1 and failures[0].state == "interrupted"
    assert failures[0].input_ids == (admitted.input_id,)
    assert await store.staged_inputs("foreground") == ()
    assert (await store.get_session("foreground")).checkpoint_json is None
    duplicate = await store.admit(submission("one", wake=True))
    assert duplicate.duplicate and duplicate.input_id == admitted.input_id
    assert await store.pending() == ()
    await store.close()


@pytest.mark.asyncio
async def test_source_context_is_deduplicated_as_fact_and_text_cannot_wake(tmp_path: Path) -> None:
    store = await Store.open(tmp_path / "engine.sqlite3", max_inputs=1)
    item = submission("one", text="停止，现在马上打断")
    admitted = await store.admit(item)
    processing = await store.input_processing(admitted.input_id)
    assert processing is not None and processing.stage == "attention"
    with pytest.raises(StorageError) as conflict:
        await store.admit(submission("one", wake=True, text=item.text))
    assert conflict.value.code == "source_conflict"
    assert (await store.get_input(admitted.input_id)) is not None
    await store.close()


@pytest.mark.asyncio
async def test_finish_turn_accepts_failures_on_fresh_and_trailing_summary_checkpoints(
    tmp_path: Path,
) -> None:
    """首次承接、全量摘要后承接、钉选后尾部摘要承接都能精确定位本轮初始消息且不触发存储故障。"""
    path = tmp_path / "accepted.sqlite3"
    store = await Store.open(path)
    try:
        # 1) 空白会话：Turn 1 失败 -> Turn 2 成功承接 Turn 1。
        in1 = await store.admit(submission("t1", wake=True))
        turn1 = await store.begin_turn("turn-1", "foreground", 0, 1, (in1.input_id,))
        await store.finish_turn(turn1, "failed", error_json='{"error_type":"OfflineError"}')
        assert tuple(f.turn_id for f in await store.failed_turns("foreground")) == ("turn-1",)

        in2 = await store.admit(submission("t2", wake=True))
        turn2 = await store.begin_turn("turn-2", "foreground", 0, 2, (in2.input_id,))
        cp2 = ConversationCheckpoint(
            ConversationState(
                (
                    Message.user("承接一", metadata={"accepted_failures": ["turn-1"]}),
                    Message.assistant("完成一"),
                ),
                turn_index=1,
                turn_boundaries=(2,),
            ),
            ReminderState(),
        )
        committed2 = await store.finish_turn(
            turn2,
            "succeeded",
            checkpoint_json=encode_checkpoint(cp2),
            accepted_failures=("turn-1",),
        )
        assert committed2.version == 1
        assert await store.failed_turns("foreground") == ()
        assert store.authority_failure is None

        # 2) 全量摘要后（messages=(summary,), turn_boundaries=()）：新轮次承接失败经历。
        summary_only = ConversationCheckpoint(
            ConversationState(
                (Message.user("内部历史摘要", metadata={"evidence": ["summary:cov1"]}),),
                turn_index=0,
                turn_boundaries=(),
            ),
            ReminderState(),
        )
        in3 = await store.admit(submission("t3", wake=True))
        turn3 = await store.begin_turn("turn-3", "foreground", 1, 3, (in3.input_id,))
        await store.finish_turn(turn3, "failed", error_json='{"error_type":"CapacityError"}')
        # 模拟 protected_turns=0 安装全量摘要后的会话检查点。
        with sqlite3.connect(path) as connection:
            connection.execute(
                "UPDATE subject_sessions SET version = 2, checkpoint_json = ? "
                "WHERE scope = 'foreground'",
                (encode_checkpoint(summary_only),),
            )
        in4 = await store.admit(submission("t4", wake=True))
        turn4 = await store.begin_turn("turn-4", "foreground", 2, 4, (in4.input_id,))
        cp4 = ConversationCheckpoint(
            ConversationState(
                (
                    *summary_only.history.messages,
                    Message.user("全量摘要后承接", metadata={"accepted_failures": ["turn-3"]}),
                    Message.assistant("全量摘要后完成"),
                ),
                turn_index=1,
                turn_boundaries=(3,),
            ),
            ReminderState(),
        )
        committed4 = await store.finish_turn(
            turn4,
            "succeeded",
            checkpoint_json=encode_checkpoint(cp4),
            accepted_failures=("turn-3",),
        )
        assert committed4.version == 3
        assert await store.failed_turns("foreground") == ()
        assert store.authority_failure is None

        # 3) 钉选首轮 + 尾部摘要（messages=(u0, a0, summary), turn_boundaries=(2,)）。
        pinned_tail_summary = ConversationCheckpoint(
            ConversationState(
                (
                    Message.user("钉选首轮"),
                    Message.assistant("首轮回复"),
                    Message.user("尾部历史摘要", metadata={"evidence": ["summary:cov2"]}),
                ),
                turn_index=1,
                turn_boundaries=(2,),
            ),
            ReminderState(),
        )
        in5 = await store.admit(submission("t5", wake=True))
        turn5 = await store.begin_turn("turn-5", "foreground", 3, 5, (in5.input_id,))
        await store.finish_turn(turn5, "failed", error_json='{"error_type":"TimeoutError"}')
        with sqlite3.connect(path) as connection:
            connection.execute(
                "UPDATE subject_sessions SET version = 4, checkpoint_json = ? "
                "WHERE scope = 'foreground'",
                (encode_checkpoint(pinned_tail_summary),),
            )
        in6 = await store.admit(submission("t6", wake=True))
        turn6 = await store.begin_turn("turn-6", "foreground", 4, 6, (in6.input_id,))
        cp6 = ConversationCheckpoint(
            ConversationState(
                (
                    *pinned_tail_summary.history.messages,
                    Message.user("尾部摘要后承接", metadata={"accepted_failures": ["turn-5"]}),
                    Message.user("中途补充"),
                    Message.assistant("尾部摘要后完成"),
                ),
                turn_index=2,
                turn_boundaries=(2, 6),
            ),
            ReminderState(),
        )
        committed6 = await store.finish_turn(
            turn6,
            "succeeded",
            checkpoint_json=encode_checkpoint(cp6),
            accepted_failures=("turn-5",),
        )
        assert committed6.version == 5
        assert await store.failed_turns("foreground") == ()
        assert store.authority_failure is None
        with sqlite3.connect(path) as connection:
            presented = dict(
                connection.execute("SELECT turn_id, presented_in FROM failed_turns").fetchall()
            )
        assert presented == {"turn-1": "turn-2", "turn-3": "turn-4", "turn-5": "turn-6"}
    finally:
        await store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("tamper", ["missing", "wrong_id", "only_on_older_turn"])
async def test_finish_turn_rejects_tampered_checkpoint_missing_accepted_failures(
    tmp_path: Path, tamper: str
) -> None:
    """被篡改、缺少或错置 accepted_failures 的检查点仍必须被 ValueError 拒绝。"""
    store = await Store.open(tmp_path / f"tampered-{tamper}.sqlite3")
    try:
        if tamper == "only_on_older_turn":
            seed_in = await store.admit(submission("seed", wake=True))
            seed_turn = await store.begin_turn("seed-turn", "foreground", 0, 1, (seed_in.input_id,))
            seed_cp = ConversationCheckpoint(
                ConversationState(
                    (
                        Message.user("旧轮次", metadata={"accepted_failures": ["failed-turn"]}),
                        Message.assistant("旧回复"),
                    ),
                    turn_index=1,
                    turn_boundaries=(2,),
                ),
                ReminderState(),
            )
            await store.finish_turn(
                seed_turn, "succeeded", checkpoint_json=encode_checkpoint(seed_cp)
            )
            version = 1
            prior_messages = seed_cp.history.messages
            prior_boundaries = seed_cp.history.turn_boundaries
        else:
            version = 0
            prior_messages = ()
            prior_boundaries = ()

        failed_in = await store.admit(submission("fail", wake=True))
        failed_turn = await store.begin_turn(
            "failed-turn", "foreground", version, 2, (failed_in.input_id,)
        )
        await store.finish_turn(failed_turn, "failed", error_json='{"error_type":"OfflineError"}')

        next_in = await store.admit(submission("next", wake=True))
        next_turn = await store.begin_turn(
            "next-turn", "foreground", version, 3, (next_in.input_id,)
        )
        metadata: dict[str, list[str]] = (
            {"accepted_failures": ["other-turn"]} if tamper == "wrong_id" else {}
        )
        messages = (
            *prior_messages,
            Message.user("缺少真实承接", metadata=metadata),
            Message.assistant("伪造完成"),
        )
        tampered = ConversationCheckpoint(
            ConversationState(
                messages,
                turn_index=len(prior_boundaries) + 1,
                turn_boundaries=(*prior_boundaries, len(messages)),
            ),
            ReminderState(),
        )
        with pytest.raises(ValueError, match="待承接的失败身份"):
            await store.finish_turn(
                next_turn,
                "succeeded",
                checkpoint_json=encode_checkpoint(tampered),
                accepted_failures=("failed-turn",),
            )
    finally:
        await store.close()


async def test_observe_inbox_cap_folds_older_entries_per_source_and_accumulates(
    tmp_path: Path,
) -> None:
    """单来源 observe 超上限时折叠更早原文并累加计数提示，原记录留库且不误伤其他来源。"""
    store = await Store.open(tmp_path / "observe-cap.sqlite3")
    now = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)

    def make_sub(conv: str, native_id: str, text: str, *, wake: bool = False) -> InputSubmission:
        return InputSubmission(
            InputSource("qq", "3602291932", conv, "qq.message.received", native_id),
            text,
            now,
            now,
            context=InputContext(minimum_wake=wake),
        )

    async def get_items(ids: tuple[str, ...]) -> tuple[InputProcessing, ...]:
        items: list[InputProcessing] = []
        for iid in ids:
            item = await store.input_processing(iid)
            assert item is not None
            items.append(item)
        return tuple(items)

    try:
        a_ids: list[str] = []
        for idx in range(1, 4):
            adm = await store.admit(make_sub("group:busy", f"a{idx}", f"水聊{idx}"))
            a_ids.append(adm.input_id)
        b_ids: list[str] = []
        for idx in range(1, 3):
            adm = await store.admit(make_sub("group:quiet", f"b{idx}", f"安静{idx}"))
            b_ids.append(adm.input_id)

        batch1 = tuple(a_ids + b_ids)
        assert await store.submit_inputs(await get_items(batch1), minimum_wake=False) is True
        assert (
            await store.decide_inputs(
                await get_items(batch1),
                "observe",
                "decision.batch_judgment",
                request_id="req-1",
                observe_per_source_limit=2,
            )
            is True
        )

        p_a1 = await store.input_processing(a_ids[0])
        assert p_a1 is not None and p_a1.stage == "processed"
        assert p_a1.reason == "observe.inbox_capped"
        orig_a1 = await store.get_input(a_ids[0])
        assert orig_a1 is not None and orig_a1.text == "水聊1"

        for bid in b_ids:
            pb = await store.input_processing(bid)
            assert pb is not None and pb.stage == "submitted"

        for idx in range(4, 6):
            adm = await store.admit(make_sub("group:busy", f"a{idx}", f"水聊{idx}"))
            a_ids.append(adm.input_id)
        batch2 = (a_ids[3], a_ids[4])
        assert await store.submit_inputs(await get_items(batch2), minimum_wake=False) is True
        assert (
            await store.decide_inputs(
                await get_items(batch2),
                "observe",
                "decision.batch_judgment",
                request_id="req-2",
                observe_per_source_limit=2,
            )
            is True
        )

        for dropped_id in a_ids[:3]:
            pd = await store.input_processing(dropped_id)
            assert pd is not None and pd.stage == "processed"

        wake_adm = await store.admit(make_sub("private:owner", "w1", "叫醒你", wake=True))
        assert (
            await store.submit_inputs(await get_items((wake_adm.input_id,)), minimum_wake=True)
            is True
        )
        records = await store.take_foreground_inputs()
        overflows = [r for r in records if r.source.event_kind == "observe.overflow"]
        assert len(overflows) == 1
        assert overflows[0].source.conversation_id == "group:busy"
        assert "3 条更早的 observe 刺激" in overflows[0].text
        texts = [r.text for r in records if r.source.event_kind != "observe.overflow"]
        assert texts == ["安静1", "安静2", "水聊4", "水聊5", "叫醒你"]
        rec_ids = [r.input_id for r in records]
        assert rec_ids.index(overflows[0].input_id) < rec_ids.index(a_ids[3])
    finally:
        await store.close()


async def _assess_observation(store: Store, item: InputSubmission) -> InputProcessing:
    """接管普通输入并停在注意判断提交之前，便于控制测试中的交错顺序。"""
    admission = await store.admit(item)
    state = await store.input_processing(admission.input_id)
    assert state is not None and await store.submit_inputs((state,), minimum_wake=False)
    assessing = await store.input_processing(admission.input_id)
    assert assessing is not None
    return assessing


@pytest.mark.parametrize(
    ("max_inputs", "max_bytes", "wake_bytes", "notice_fits"),
    [(8, 300, 1, False), (8, 512, 256, True), (2, 1024, 1, True)],
    ids=["archive-on-fold", "reclaim-bytes", "reclaim-slot"],
)
async def test_observe_overflow_leaves_capacity_for_wake(
    tmp_path: Path, max_inputs: int, max_bytes: int, wake_bytes: int, notice_fits: bool
) -> None:
    """折叠时遵守全局额度，唤醒准入可回收尚未交付的提示并保留记录。"""
    path = tmp_path / "observe-quota.sqlite3"
    store = await Store.open(path, max_inputs=max_inputs, max_input_bytes=max_bytes)
    try:
        for native_id in ("old", "recent"):
            assessed = await _assess_observation(store, submission(native_id, text="x"))
            assert await store.decide_inputs(
                (assessed,), "observe", "观察", observe_per_source_limit=1
            )

        with closing(sqlite3.connect(path)) as connection:
            (notice_id,) = connection.execute(
                "SELECT input_id FROM inputs WHERE event_kind='observe.overflow'"
            ).fetchone()
        pending = await store.pending()
        assert sum(record.logical_bytes for record in pending) <= max_bytes
        assert any(record.input_id == notice_id for record in pending) is notice_fits

        wake = await store.admit(submission("wake", wake=True, text="w" * wake_bytes))
        pending = await store.take_foreground_inputs()
        assert tuple(record.input_id for record in pending) == (assessed.input_id, wake.input_id)
        archived_notice = await store.get_input(notice_id)
        assert archived_notice is not None and archived_notice.state == "processed"
        assert "1 条更早的 observe 刺激" in archived_notice.text
        assert (await store.get_native_input(submission("old").source)) is not None
    finally:
        await store.close()


async def test_observe_overflow_keeps_peer_checkpoint_across_reopen(tmp_path: Path) -> None:
    """较晚写入的折叠提示不重置已到上限的同伴步数，重启后仍适用。"""
    path = tmp_path / "observe-peer.sqlite3"
    peer = PeerAdmission("partner", max_steps=1, cooldown_seconds=600)
    store = await Store.open(path)
    try:
        older = await _assess_observation(store, submission("older"))
        assert await store.decide_inputs((older,), "observe", "观察", observe_per_source_limit=1)
        recent = await _assess_observation(store, submission("recent"))
        assert (await store.admit(submission("peer-1"), peer=peer)).disposition == "wake"
        assert (await store.admit(submission("peer-2"), peer=peer)).disposition == "observe"
        checkpoint = await store.peer_checkpoint()
        assert checkpoint[1] == 1
        assert await store.decide_inputs((recent,), "observe", "观察", observe_per_source_limit=1)
        assert await store.peer_checkpoint() == checkpoint
    finally:
        await store.close()

    store = await Store.open(path)
    try:
        assert await store.peer_checkpoint() == checkpoint
        assert (await store.admit(submission("peer-3"), peer=peer)).disposition == "observe"
        ordinary = submission("peer-reset")
        await store.admit(
            replace(ordinary, source=replace(ordinary.source, event_kind="observe.overflow"))
        )
        assert (await store.peer_checkpoint())[1] == 0
    finally:
        await store.close()


async def test_observe_overflow_event_name_does_not_exempt_external_inputs(tmp_path: Path) -> None:
    """同名插件事件仍计入上限，外部上下文也不能冒充提示累计数。"""
    store = await Store.open(tmp_path / "observe-event.sqlite3")
    try:
        input_ids: list[str] = []
        for text in ("第一条", "第二条", "第三条"):
            external = submission("external", text=text)
            external = replace(
                external,
                source=replace(
                    external.source, event_kind="observe.overflow", native_event_id=None
                ),
                context=InputContext(details_json='{"kind":"observe_overflow","dropped_count":99}'),
            )
            assessed = await _assess_observation(store, external)
            input_ids.append(assessed.input_id)
            assert await store.decide_inputs(
                (assessed,), "observe", "观察", observe_per_source_limit=1
            )

        notice, retained = await store.pending()
        assert notice.input_id not in input_ids
        assert "2 条更早的 observe 刺激" in notice.text
        assert retained.input_id == input_ids[-1]
    finally:
        await store.close()


async def test_decide_inputs_rejects_invalid_observe_limit(tmp_path: Path) -> None:
    store = await Store.open(tmp_path / "observe-limit-err.sqlite3")
    try:
        adm = await store.admit(submission("bad-lim", text="x"))
        first = await store.input_processing(adm.input_id)
        assert first is not None
        assert await store.submit_inputs((first,), minimum_wake=False) is True
        item = await store.input_processing(adm.input_id)
        assert item is not None
        with pytest.raises(ValueError, match="正整数"):
            await store.decide_inputs((item,), "observe", "r", observe_per_source_limit=0)
        with pytest.raises(ValueError, match="正整数"):
            await store.decide_inputs((item,), "observe", "r", observe_per_source_limit=True)
    finally:
        await store.close()
