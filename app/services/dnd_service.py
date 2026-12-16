import asyncio
import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Dict, Any, Optional, Tuple, Callable, Set
from app.config import DATA_DIR
from app.services.settings_service import settings_manager
from app.services.calendar_service import calendar_service
from app.core.logger import get_logger

log = get_logger("DND")
DND_QUEUE_FILE = DATA_DIR / "dnd_queue.json"

_DYNAMIC_CAST_GROUP_RE = re.compile(r"^\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}:(\d+)$")


def _is_dynamic_cast_group_addr(token: str) -> bool:
    m = _DYNAMIC_CAST_GROUP_RE.match(str(token or "").strip())
    return bool(m and int(m.group(1)) != 8009)


def _normalize_target_key(targets: Any) -> Tuple[str, ...]:
    if targets is None:
        return ("__default__",)
    if isinstance(targets, str):
        parts = [t.strip().lower() for t in targets.split(",") if t.strip()]
    elif isinstance(targets, (list, tuple)):
        parts = [str(t).strip().lower() for t in targets if str(t).strip()]
    else:
        parts = [str(targets).strip().lower()]
    if not parts or parts == ["default"]:
        return ("__default__",)
    return tuple(sorted(parts))


class DndService:

    def __init__(self):
        self.queue: List[Dict[str, Any]] = self._load_queue()
        self.history: List[Dict[str, Any]] = []
        self.was_dnd_active: bool = False
        self._speaker_executor: Optional[Callable] = None
        self._stop_executor: Optional[Callable] = None
        self._tick_task: Optional[asyncio.Task] = None
        self._flush_lock = asyncio.Lock()

    def set_speaker_executor(self, executor: Callable):
        self._speaker_executor = executor

    def set_stop_executor(self, executor: Callable):
        self._stop_executor = executor

    async def notify_dnd_activated(self, room_tags: Optional[Set[str]] = None) -> int:
        """
        DND または部屋単位 VC 自動ミュートが有効化された瞬間に呼び出され、
        stopOnMute 設定が有効なら再生中のアクティブな音声を即中断する。
        """
        dnd_conf = settings_manager.get().get("dnd", {})
        if not dnd_conf.get("stopOnMute", True):
            return 0
        if not self._stop_executor:
            return 0
        try:
            import inspect
            sig = inspect.signature(self._stop_executor)
            if "room_tags" in sig.parameters:
                stopped = await self._stop_executor(room_tags=room_tags)
            else:
                stopped = await self._stop_executor()
            return int(stopped or 0)
        except Exception as e:
            log.warning(f"Failed to stop active playbacks on DND activation: {e}")
            return 0

    def start_background_tasks(self):
        if self._tick_task is None or self._tick_task.done():
            self._tick_task = asyncio.create_task(self._tick_loop())

    def stop(self):
        if self._tick_task and not self._tick_task.done():
            self._tick_task.cancel()
        self._tick_task = None

    async def _tick_loop(self):
        log.info("Starting DND background monitor loop...")
        while True:
            try:
                await self.tick()
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                break
            except Exception as e:
                log.error(f"Error in DND tick: {e}", exc_info=True)
                await asyncio.sleep(60)

    async def tick(self):
        status = self.get_global_status()
        is_active = status.get("isActive", False)
        status_changed = (self.was_dnd_active != is_active)
        if self.was_dnd_active and not is_active:
            log.info("DND mode deactivated. Flushing queued notifications...")
            await self.check_and_flush_queue()
        elif not self.was_dnd_active and is_active:
            log.info(f"DND mode activated ({status.get('reason') or 'auto'}). Stopping active playbacks if enabled...")
            await self.notify_dnd_activated()
        self.was_dnd_active = is_active
        if status_changed:
            from app.services.event_service import event_service
            await event_service.broadcast("dnd_status", status)

    def record_history(self, text: str, reason: str, action: str, target: str = ""):
        self.history.insert(0, {
            "id": f"dnd_hist_{int(time.time()*1000)}",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "text": text,
            "target": target,
            "reason": reason,
            "action": action
        })
        if len(self.history) > 50:
            self.history = self.history[:50]

    def get_history(self) -> List[Dict[str, Any]]:
        return self.history

    def clear_history(self):
        self.history = []

    def _load_queue(self) -> List[Dict[str, Any]]:
        if DND_QUEUE_FILE.exists():
            try:
                with open(DND_QUEUE_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, list):
                        now_ts = time.time()
                        valid = []
                        for item in data:
                            if not item or not item.get("text"):
                                continue
                            valid.append(item)
                        return valid
            except Exception as e:
                log.warning(f"Failed to load DND queue: {e}")
        return []

    def _save_queue(self):
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            tmp_path = DND_QUEUE_FILE.with_suffix(".tmp")
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(self.queue, f, ensure_ascii=False, indent=2)
            tmp_path.replace(DND_QUEUE_FILE)
        except Exception as e:
            log.error(f"Queue save error: {e}")

    def evaluate(self, active_event_title: Optional[str] = None, urgent: bool = False) -> Dict[str, Any]:
        """
        DND 状態を多層評価
        """
        dnd_conf = settings_manager.get().get("dnd", {})
        if not dnd_conf.get("enabled", True) or urgent:
            return {"active": False, "isActive": False, "reason": "", "action": "none"}

        action = dnd_conf.get("action", "skip")
        whisper_vol = dnd_conf.get("whisperVolume", 10)
        target_scope = dnd_conf.get("targetScope", "all")
        target_devices = dnd_conf.get("targetDevices", [])

        now = datetime.now()
        now_ts = now.timestamp()

        # 1. 手動即時ミュート
        manual_until = dnd_conf.get("manualUntil")
        if manual_until:
            try:
                until_val = float(manual_until)
            except (ValueError, TypeError):
                until_val = 0
            if until_val > now_ts:
                return {
                    "active": True,
                    "isActive": True,
                    "reason": dnd_conf.get("manualReason") or "手動一時ミュート中",
                    "action": action,
                    "whisperVolume": whisper_vol,
                    "targetScope": target_scope,
                    "targetDevices": target_devices,
                    "until": datetime.fromtimestamp(until_val, tz=timezone.utc).isoformat()
                }

        # 2. カレンダー会議連動
        include_all_day = bool(dnd_conf.get("calendarIncludeAllDay", False))
        meeting_titles = [active_event_title] if active_event_title else calendar_service.get_current_meeting_titles(include_all_day=include_all_day)
        if dnd_conf.get("calendarEnabled", True) and meeting_titles:
            mode = dnd_conf.get("calendarMode", "keywords")
            if mode == "all":
                first_title = meeting_titles[0]
                return {
                    "active": True,
                    "isActive": True,
                    "reason": f"カレンダー予定中: {first_title}",
                    "action": action,
                    "whisperVolume": whisper_vol,
                    "targetScope": target_scope,
                    "targetDevices": target_devices
                }
            else:
                keywords_str = dnd_conf.get("calendarKeywords", "")
                keywords = [k.strip().lower() for k in keywords_str.split(",") if k.strip()]
                for m_title in meeting_titles:
                    title_lower = m_title.lower()
                    matched = next((k for k in keywords if k in title_lower), None)
                    if matched:
                        return {
                            "active": True,
                            "isActive": True,
                            "reason": f"会議中 ({matched}): {m_title}",
                            "action": action,
                            "whisperVolume": whisper_vol,
                            "targetScope": target_scope,
                            "targetDevices": target_devices
                        }

        # 3. 曜日・時間帯定時スケジュール
        if dnd_conf.get("scheduleEnabled", False):
            current_day = str((now.weekday() + 1) % 7) # 0=Sun..6=Sat
            current_time = now.strftime("%H:%M")

            for s in dnd_conf.get("schedules", []):
                if not s.get("enabled", True):
                    continue
                if current_day in s.get("days", []):
                    st = s.get("startTime", "00:00")
                    et = s.get("endTime", "23:59")
                    if st <= et:
                        in_range = (st <= current_time <= et)
                    else: # 日またぎ
                        in_range = (current_time >= st or current_time <= et)

                    if in_range:
                        return {
                            "active": True,
                            "isActive": True,
                            "reason": f"定時スケジュール ({s.get('name', 'DND')})",
                            "action": action,
                            "whisperVolume": whisper_vol,
                            "targetScope": target_scope,
                            "targetDevices": target_devices
                        }

        return {"active": False, "isActive": False, "reason": "", "action": "none"}

    def is_in_dnd(self) -> bool:
        """現在 DND（おやすみ・会議モード）中かどうかをブール値で返却"""
        meeting_title = calendar_service.get_current_meeting_title()
        res = self.evaluate(active_event_title=meeting_title)
        return bool(res.get("isActive") or res.get("active"))


    def get_global_status(self) -> Dict[str, Any]:
        """
        GUI が要求する完全なステータス構造
        """
        dnd_conf = settings_manager.get().get("dnd", {})
        meeting_title = calendar_service.get_current_meeting_title()
        eval_res = self.evaluate(active_event_title=meeting_title)
        q_len = len(self.queue)

        active_cal = None
        if meeting_title:
            active_cal = {
                "summary": meeting_title,
                "isAllDay": False
            }

        from app.services.client_speaker_service import client_speaker_service
        vc_muted_rooms = sorted(client_speaker_service.get_vc_muted_rooms())
        vc_details = client_speaker_service.get_vc_active_details()

        return {
            "enabled": bool(dnd_conf.get("enabled", True)),
            "isActive": eval_res.get("isActive", False),
            "active": eval_res.get("active", False),
            "reason": eval_res.get("reason") or None,
            "until": eval_res.get("until") or None,
            "action": eval_res.get("action", "skip"),
            "whisperVolume": eval_res.get("whisperVolume", 10),
            "stopOnMute": bool(dnd_conf.get("stopOnMute", True)),
            "activeCalendarEvent": active_cal,
            "queuedCount": q_len,
            "queueCount": q_len,
            "vcMutedRooms": vc_muted_rooms,
            "vcDetails": vc_details,
        }

    def add_to_queue(self, payload: Dict[str, Any]):
        item = {
            "id": f"q_{int(time.time()*1000)}",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            **payload
        }
        self.queue.append(item)
        self._save_queue()
        log.info(f"Appended message to DND queue ({len(self.queue)} items): '{payload.get('text', '')[:30]}'")

    def get_queue(self) -> List[Dict[str, Any]]:
        return self.queue

    def clear_queue(self) -> List[Dict[str, Any]]:
        cleared = list(self.queue)
        self.queue = []
        self._save_queue()
        return cleared

    async def _call_speaker(self, **kwargs):
        if not self._speaker_executor:
            return
        import inspect
        sig = inspect.signature(self._speaker_executor)
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        filtered = {k: v for k, v in kwargs.items() if has_var_kw or k in sig.parameters}
        return await self._speaker_executor(**filtered)

    def _resolve_logical_group(self, targets: Any) -> Tuple[Tuple[str, ...], Any]:
        """
        DND キュー項目の targets を論理的な送信先キーへ正規化し、
        同一 Cast グループの失効 IP:port 揺れや default / defaultDeviceId の不一致を統合する。
        戻り値: (group_key, resolved_target_for_playback)
        """
        raw_key = _normalize_target_key(targets)
        raw_def = settings_manager.get_default_device_id()
        default_id = raw_def.strip() if isinstance(raw_def, str) else ""

        from app.services.devices_service import device_manager
        try:
            current_devs = device_manager.get_current_devices_sync()
        except Exception:
            current_devs = []
        if not isinstance(current_devs, list):
            current_devs = []
        cast_groups = [
            d for d in current_devs
            if isinstance(d, dict) and d.get("type") == "google" and d.get("isGroup")
        ]

        def _canonicalize_token(tok: str, _from_default: bool = False) -> Tuple[str, Optional[str]]:
            if tok in ("__default__", "default"):
                if default_id and not _from_default:
                    def_lower = default_id.lower()
                    if def_lower not in ("__default__", "default"):
                        lk, pref = _canonicalize_token(def_lower, _from_default=True)
                        # default のままなら None を優先（元のテスト互換）
                        return lk, pref
                return "__default__", None

            try:
                dev = device_manager.find_device(tok)
            except Exception:
                dev = None

            if isinstance(dev, dict) and dev.get("model") != "Custom IP":
                if dev.get("isGroup"):
                    gkey = f"group:{str(dev.get('id') or dev.get('name') or tok).strip().lower()}"
                    gpref = dev.get("name") or dev.get("ip")
                    return gkey, (str(gpref) if gpref else None)
                dkey = f"{str(dev.get('type') or 'dev').lower()}:{str(dev.get('id') or dev.get('ip') or tok).strip().lower()}"
                dpref = dev.get("ip") or dev.get("name") or tok
                return dkey, (str(dpref) if dpref else None)

            if _is_dynamic_cast_group_addr(tok):
                if len(cast_groups) == 1:
                    cg = cast_groups[0]
                    gkey = f"group:{str(cg.get('id') or cg.get('name') or tok).strip().lower()}"
                    gpref = cg.get("name") or cg.get("ip")
                    return gkey, (str(gpref) if gpref else None)
                elif len(cast_groups) == 0:
                    pref = default_id if (default_id and _is_dynamic_cast_group_addr(default_id)) else None
                    return "google_cast_group_dynamic", pref
                return tok, tok

            return tok, None

        logical_keys: List[str] = []
        preferred_list: List[str] = []
        all_resolved = True

        for tok in raw_key:
            lk, pref = _canonicalize_token(tok)
            logical_keys.append(lk)
            if pref:
                preferred_list.append(pref)
            else:
                all_resolved = False

        group_key = tuple(sorted(set(logical_keys)))
        if group_key == ("__default__",):
            return group_key, None

        if preferred_list and all_resolved:
            deduped = list(dict.fromkeys(preferred_list))
            resolved_target: Any = deduped[0] if len(deduped) == 1 else deduped
            return group_key, resolved_target

        if preferred_list and group_key == ("google_cast_group_dynamic",):
            return group_key, preferred_list[0]

        if raw_key == ("__default__",):
            return group_key, None

        return group_key, targets

    def _is_flush_blocked(self, room_tag: Optional[str] = None) -> bool:
        """フラッシュ進行中に再び DND や対象部屋 VC が有効になった場合は True"""
        if self.is_in_dnd():
            return True
        if room_tag:
            from app.services.client_speaker_service import client_speaker_service
            if room_tag in client_speaker_service.get_vc_muted_rooms():
                return True
        return False

    def _requeue_unflushed(self, remaining_items: List[Dict[str, Any]]):
        """中断時に未再生アイテムを順序を保ってキュー先頭へ書き戻す"""
        if not remaining_items:
            return
        self.queue = list(remaining_items) + list(self.queue)
        self._save_queue()
        log.info(f"Aborted DND flush because DND/VC became active again; re-queued {len(remaining_items)} item(s).")

    async def _flush_items(
        self,
        items: List[Dict[str, Any]],
        release_reason: str = "おやすみ・会議モードが終了しました",
        room_tag: Optional[str] = None,
    ) -> int:
        if not items or not self._speaker_executor:
            return 0

        log.info(f"Flushing {len(items)} queued messages ({release_reason})...")
        from app.services.ai_service import ai_service
        from app.services.history_service import history_manager
        dnd_conf = settings_manager.get().get("dnd", {})
        ai_enabled = dnd_conf.get("aiSummaryEnabled", True)
        threshold = int(dnd_conf.get("aiSummaryThreshold", 2))

        # 論理宛先ごとにグループ化 (キュー投入順を保持)
        groups: Dict[Tuple[str, ...], Dict[str, Any]] = {}
        for item in items:
            gkey, resolved_target = self._resolve_logical_group(item.get("targets"))
            if gkey not in groups:
                groups[gkey] = {"target": resolved_target, "items": []}
            elif resolved_target is not None and groups[gkey]["target"] is None:
                groups[gkey]["target"] = resolved_target
            groups[gkey]["items"].append(item)

        group_list = list(groups.values())
        flushed_count = 0

        def _collect_remaining(start_group_idx: int, start_item_idx: int = 0) -> List[Dict[str, Any]]:
            rem: List[Dict[str, Any]] = []
            if start_group_idx < len(group_list):
                rem.extend(group_list[start_group_idx]["items"][start_item_idx:])
                for next_g in group_list[start_group_idx + 1:]:
                    rem.extend(next_g["items"])
            return rem

        for g_idx, grp in enumerate(group_list):
            if self._is_flush_blocked(room_tag):
                self._requeue_unflushed(_collect_remaining(g_idx))
                return flushed_count

            group_items = grp["items"]
            target_speaker = grp["target"]
            messages = [it.get("text", "") for it in group_items if it.get("text")]
            hist_ids = [it.get("history_id") for it in group_items if it.get("history_id")]

            if ai_enabled and len(messages) >= threshold:
                try:
                    summary_text = await ai_service.summarize_dnd_messages(messages)
                    if self._is_flush_blocked(room_tag):
                        self._requeue_unflushed(_collect_remaining(g_idx))
                        return flushed_count
                    if summary_text:
                        announce_text = f"{release_reason}。保留されていた {len(group_items)} 件の通知をAIが要約してお知らせします。{summary_text}"
                        await self._call_speaker(
                            text=announce_text,
                            targets=target_speaker,
                            urgent=True,
                            source="dnd_queue",
                            source_label="DND保留再生",
                            was_queued=True
                        )
                        history_manager.mark_queued_as_released(hist_ids, note=f"AI要約により保留再生完了 ({len(group_items)}件)")
                        flushed_count += len(group_items)
                        await asyncio.sleep(0.5)
                        continue
                except Exception as e:
                    log.warning(f"AI summarization failed for target {target_speaker}, falling back to sequential play: {e}")

            for i_idx, it in enumerate(group_items):
                if self._is_flush_blocked(room_tag):
                    self._requeue_unflushed(_collect_remaining(g_idx, i_idx))
                    return flushed_count
                t = it.get("text", "")
                if t:
                    await self._call_speaker(
                        text=t,
                        targets=target_speaker if target_speaker is not None else it.get("targets"),
                        urgent=True,
                        source="dnd_queue",
                        source_label="DND保留再生",
                        was_queued=True,
                        existing_history_id=it.get("history_id")
                    )
                flushed_count += 1
                await asyncio.sleep(0.5)

        return flushed_count

    async def check_and_flush_queue(self) -> int:
        async with self._flush_lock:
            if not self.queue or not self._speaker_executor:
                return 0
            if self.is_in_dnd():
                return 0

            from app.services.client_speaker_service import client_speaker_service
            muted_rooms = client_speaker_service.get_vc_muted_rooms()

            # まだ VC 参加中の部屋向けキューだけは残し、解放可能なアイテムを取り出す
            ready_items: List[Dict[str, Any]] = []
            remaining_items: List[Dict[str, Any]] = []
            for item in self.queue:
                r_tag = item.get("room_tag")
                if r_tag and r_tag in muted_rooms:
                    remaining_items.append(item)
                else:
                    ready_items.append(item)

            if not ready_items:
                return 0

            self.queue = remaining_items
            self._save_queue()
            return await self._flush_items(ready_items, release_reason="おやすみ・会議モードが終了しました")

    async def check_and_flush_room_queue(self, room_tag: str) -> int:
        """指定した部屋の VC 自動ミュート解除時に、その部屋向けに保留されていた通知をフラッシュ"""
        if not room_tag:
            return 0
        async with self._flush_lock:
            if not self.queue or not self._speaker_executor:
                return 0
            # 全体 DND がまだ有効中、またはまだ同部屋で別 PC が VC 中なら保留継続
            if self.is_in_dnd():
                return 0
            from app.services.client_speaker_service import client_speaker_service
            if room_tag in client_speaker_service.get_vc_muted_rooms():
                return 0

            ready_items: List[Dict[str, Any]] = []
            remaining_items: List[Dict[str, Any]] = []
            for item in self.queue:
                if item.get("room_tag") == room_tag:
                    ready_items.append(item)
                else:
                    remaining_items.append(item)

            if not ready_items:
                return 0

            self.queue = remaining_items
            self._save_queue()
            return await self._flush_items(
                ready_items,
                release_reason=f"部屋「{room_tag}」の通話・会議が終了しました",
                room_tag=room_tag,
            )

    # エイリアス
    get_status = get_global_status

dnd_service = DndService()
