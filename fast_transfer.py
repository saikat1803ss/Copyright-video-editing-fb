import asyncio
import hashlib
import inspect
import io
import logging
import math
import os
import time
from pathlib import PurePath
from typing import BinaryIO, Callable, Optional, Union

import pyrogram
from pyrogram import StopTransmission, raw
from pyrogram.file_id import FileId, FileType
from pyrogram.session import Auth, Session
import pyrogram.session.session as pyro_session

import config

logger = logging.getLogger("video_bot.transfer")

# সমান্তরাল ট্রান্সফার সংখ্যা অনুযায়ী প্রতি জবে সেশন ব্যালেন্স করা
_ACTIVE_TRANSFERS = {"up": 0, "down": 0}


def _calc_sessions(kind: str, total_parts: int, file_size: int = 0) -> int:
    active = max(1, _ACTIVE_TRANSFERS.get(kind, 1))
    # সর্বোচ্চ ক্লিন ডাউনলোড ও আপলোড স্পিডের জন্য সুইট-স্পট সমান্তরাল সেশন স্কেলিং
    if kind == "up":
        if file_size > 0 and file_size <= 15 * 1024 * 1024:
            size_cap = 6
        elif file_size > 0 and file_size <= 50 * 1024 * 1024:
            size_cap = 8
        else:
            size_cap = 10
        target = size_cap if active <= 1 else max(5, min(size_cap, 14 // active))
    else:
        if file_size > 0 and file_size <= 15 * 1024 * 1024:
            size_cap = 4
        elif file_size > 0 and file_size <= 50 * 1024 * 1024:
            size_cap = 6
        else:
            size_cap = 8
        target = size_cap if active <= 1 else max(3, min(size_cap, 10 // active))
    return max(1, min(target, total_parts))


def configure_fast_sessions() -> None:
    """
    বড় ফাইল আপলোড/ডাউনলোডের সময় দ্রুত রিট্রাই ও সর্বোচ্চ থ্রুপুট নিশ্চিত করতে
    Pyrogram Session টাইমআউট মানগুলো টিউন করে।
    (PING_INTERVAL অবশ্যই ৫ সেকেন্ড রাখতে হবে যাতে TCP ১০ সেকেন্ডের recv টাইমআউট না হয়)
    """
    pyro_session.Session.WAIT_TIMEOUT = 10
    pyro_session.Session.START_TIMEOUT = 4
    pyro_session.Session.MAX_RETRIES = 5
    pyro_session.Session.PING_INTERVAL = 5


async def _get_dc_auth_key(client: pyrogram.Client, dc_id: int, storage_dc: int, test_mode: bool) -> tuple[bytes, bool]:
    """
    প্রয়োজনীয় ডেটাসেন্টার (DC) এর জন্য auth_key এনে ক্যাশ করে।
    রিটার্ন করে: (auth_key, needs_import_auth)
    """
    if dc_id == storage_dc:
        return await client.storage.auth_key(), False

    cache: dict[tuple[int, bool], bytes] = getattr(client, "_dc_auth_cache", {})
    key = (dc_id, test_mode)
    if key in cache:
        return cache[key], False

    auth_key = await Auth(client, dc_id, test_mode).create()
    cache[key] = auth_key
    setattr(client, "_dc_auth_cache", cache)
    return auth_key, True


async def fast_save_file(
    client: pyrogram.Client,
    path: Union[str, BinaryIO],
    file_id: Optional[int] = None,
    file_part: int = 0,
    progress: Optional[Callable] = None,
    progress_args: tuple = (),
):
    """
    একাধিক সমান্তরাল MTProto মিডিয়া সেশন ও পাইপলাইনড ওয়ার্কার (Pipelined Workers) ব্যবহার করে
    বড় ভিডিও সর্বোচ্চ স্পিডে আপলোড করে এবং কোনো চাঙ্ক ড্রপ হলে স্বয়ংক্রিয়ভাবে রিট্রাই করে।
    """
    if path is None:
        return None

    # ছোট ফাইল (<= 1.5 MB) বা সিঙ্গেল পার্ট রিট্রাই হলে স্ট্যান্ডার্ড আপলোড ব্যবহার
    if isinstance(path, (str, PurePath)) and os.path.isfile(path):
        size_check = os.path.getsize(path)
    else:
        size_check = 0

    if file_id is not None or (0 < size_check <= 1.5 * 1024 * 1024):
        return await pyrogram.Client.save_file(
            client,
            path,
            file_id=file_id,
            file_part=file_part,
            progress=progress,
            progress_args=progress_args,
        )

    _ACTIVE_TRANSFERS["up"] += 1
    try:
        async with client.save_file_semaphore:
            part_size = 512 * 1024
            if isinstance(path, (str, PurePath)):
                fp = open(path, "rb")
            elif isinstance(path, io.IOBase):
                fp = path
            else:
                raise ValueError("অবৈধ ফাইল পাথ।")

            file_name = os.path.basename(getattr(fp, "name", "video.mp4")) or "video.mp4"
            fp.seek(0, io.SEEK_END)
            file_size = fp.tell()
            fp.seek(0)

            if file_size == 0:
                if isinstance(path, (str, PurePath)):
                    fp.close()
                raise ValueError("ফাইলের সাইজ ০ বাইট।")

            file_total_parts = int(math.ceil(file_size / part_size))
            is_big = file_size > 10 * 1024 * 1024
            if file_size <= 1.5 * 1024 * 1024:
                if isinstance(path, (str, PurePath)):
                    fp.close()
                return await pyrogram.Client.save_file(
                    client, path, file_id=file_id, file_part=file_part,
                    progress=progress, progress_args=progress_args,
                )

            gen_file_id = client.rnd_id()
            dc_id = await client.storage.dc_id()
            auth_key = await client.storage.auth_key()
            test_mode = await client.storage.test_mode()

            num_sessions = _calc_sessions("up", file_total_parts, file_size)
            pipelines = 3
            total_workers = min(num_sessions * pipelines, file_total_parts)

            queue: asyncio.Queue = asyncio.Queue(maxsize=max(16, total_workers * 3))
            sessions: list[Session] = []
            uploaded_bytes = 0
            last_prog_ts = 0.0
            progress_lock = asyncio.Lock()
            first_error: Optional[BaseException] = None
            t_start = time.monotonic()
            md5_hash = None if is_big else hashlib.md5()

            logger.info(
                "⬆️ Fast upload শুরু: %.1f MB (%d parts, %d sessions × %d pipelines)",
                file_size / (1024 * 1024),
                file_total_parts,
                num_sessions,
                pipelines,
            )

            async def _report_progress(delta: int) -> None:
                nonlocal uploaded_bytes, last_prog_ts
                should_emit = False
                async with progress_lock:
                    uploaded_bytes = min(file_size, uploaded_bytes + delta)
                    curr = uploaded_bytes
                    now = asyncio.get_running_loop().time()
                    if curr >= file_size or (now - last_prog_ts) >= 0.8:
                        last_prog_ts = now
                        should_emit = True
                if progress and should_emit:
                    if inspect.iscoroutinefunction(progress):
                        await progress(curr, file_size, *progress_args)
                    else:
                        progress(curr, file_size, *progress_args)

            async def _worker(worker_idx: int) -> None:
                nonlocal first_error
                while True:
                    item = await queue.get()
                    if item is None:
                        queue.task_done()
                        return
                    part_idx, chunk = item
                    if is_big:
                        rpc = raw.functions.upload.SaveBigFilePart(
                            file_id=gen_file_id,
                            file_part=part_idx,
                            file_total_parts=file_total_parts,
                            bytes=chunk,
                        )
                    else:
                        rpc = raw.functions.upload.SaveFilePart(
                            file_id=gen_file_id,
                            file_part=part_idx,
                            bytes=chunk,
                        )
                    last_err: Optional[Exception] = None
                    n_sess = max(1, len(sessions))
                    for attempt in range(8):
                        if first_error is not None:
                            break
                        sess = sessions[(worker_idx + attempt) % n_sess]
                        try:
                            await asyncio.wait_for(sess.invoke(rpc, sleep_threshold=15), timeout=12.0)
                            await _report_progress(len(chunk))
                            last_err = None
                            break
                        except StopTransmission:
                            first_error = StopTransmission()
                            break
                        except Exception as exc:
                            last_err = exc
                            await asyncio.sleep(0.05 if attempt == 0 else min(0.25 * attempt, 1.5))
                    if last_err is not None and first_error is None:
                        first_error = last_err
                    queue.task_done()

            try:
                async def _create_and_start() -> Session:
                    s = Session(client, dc_id, auth_key, test_mode, is_media=True)
                    await s.start()
                    return s

                sessions = list(await asyncio.gather(*[_create_and_start() for _ in range(num_sessions)]))
                workers = [
                    asyncio.create_task(_worker(i))
                    for i in range(total_workers)
                ]

                part_idx = 0
                while True:
                    if first_error is not None:
                        raise first_error
                    chunk = fp.read(part_size)
                    if not chunk:
                        break
                    if md5_hash is not None:
                        md5_hash.update(chunk)
                    await queue.put((part_idx, chunk))
                    part_idx += 1

                for _ in workers:
                    await queue.put(None)
                await asyncio.gather(*workers)

                if first_error is not None:
                    raise first_error

                elapsed = max(0.01, time.monotonic() - t_start)
                logger.info(
                    "✅ Fast upload সম্পন্ন: %.1f MB in %.1fs (%.2f MB/s)",
                    file_size / (1024 * 1024),
                    elapsed,
                    (file_size / (1024 * 1024)) / elapsed,
                )

                if is_big:
                    return raw.types.InputFileBig(
                        id=gen_file_id,
                        parts=file_total_parts,
                        name=file_name,
                    )
                return raw.types.InputFile(
                    id=gen_file_id,
                    parts=file_total_parts,
                    name=file_name,
                    md5_checksum=md5_hash.hexdigest() if md5_hash else "",
                )
            finally:
                await asyncio.gather(*(s.stop() for s in sessions), return_exceptions=True)
                if isinstance(path, (str, PurePath)):
                    fp.close()
    finally:
        _ACTIVE_TRANSFERS["up"] = max(0, _ACTIVE_TRANSFERS["up"] - 1)


async def fast_download_video(
    client: pyrogram.Client,
    message: pyrogram.types.Message,
    dest_path: str,
    progress: Optional[Callable[[int, int], None]] = None,
    cancel_event: Optional[asyncio.Event] = None,
) -> str:
    """
    একাধিক সমান্তরাল MTProto মিডিয়া সেশন ও পাইপলাইনড ওয়ার্কার দিয়ে ১MB চাঙ্ক একসাথে ডাউনলোড করে।
    কোনো কারণে ডিসি/সিডিএন সমস্যা হলে নিরাপদে স্ট্যান্ডার্ড download_media-তে ফিরে আসে।
    """
    media = message.video or message.document
    if not media or not getattr(media, "file_size", 0) or media.file_size <= 1.5 * 1024 * 1024:
        res = await client.download_media(message, file_name=dest_path, progress=progress)
        return res

    file_size: int = int(media.file_size)
    file_id_obj = FileId.decode(media.file_id)
    if file_id_obj.file_type in {FileType.CHAT_PHOTO, FileType.PHOTO}:
        return await client.download_media(message, file_name=dest_path, progress=progress)

    # গুরুত্বপূর্ণ: Pyrogram InputDocumentFileLocation.write()-এ thumb_size None হলে এরর দেয়, তাই "" দেওয়া হলো
    location = raw.types.InputDocumentFileLocation(
        id=file_id_obj.media_id,
        access_hash=file_id_obj.access_hash,
        file_reference=file_id_obj.file_reference,
        thumb_size=file_id_obj.thumbnail_size or "",
    )

    chunk_size = 1024 * 1024  # ১ MB চাঙ্ক (সর্বোচ্চ স্পিড)
    total_parts = int(math.ceil(file_size / chunk_size))
    dc_id = file_id_obj.dc_id
    storage_dc = await client.storage.dc_id()
    test_mode = await client.storage.test_mode()

    auth_key, needs_import = await _get_dc_auth_key(client, dc_id, storage_dc, test_mode)

    _ACTIVE_TRANSFERS["down"] += 1
    num_sessions = _calc_sessions("down", total_parts, file_size)
    pipelines = 3
    total_workers = min(num_sessions * pipelines, total_parts)

    part_queue: asyncio.Queue = asyncio.Queue()
    for idx in range(total_parts):
        part_queue.put_nowait(idx)

    sessions: list[Session] = []
    downloaded_bytes = 0
    last_dl_prog_ts = 0.0
    progress_lock = asyncio.Lock()
    first_error: Optional[BaseException] = None
    fallback_needed = False
    t_start = time.monotonic()

    os.makedirs(os.path.dirname(os.path.abspath(dest_path)), exist_ok=True)
    fd = os.open(dest_path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o644)
    try:
        os.ftruncate(fd, file_size)
    except OSError:
        pass

    logger.info(
        "⬇️ Fast download শুরু: %.1f MB (DC%d, %d parts, %d sessions × %d pipelines)",
        file_size / (1024 * 1024),
        dc_id,
        total_parts,
        num_sessions,
        pipelines,
    )

    async def _start_media_session(import_auth: bool = False) -> Session:
        sess = Session(client, dc_id, auth_key, test_mode, is_media=True)
        await sess.start()
        if import_auth:
            exported = await client.invoke(raw.functions.auth.ExportAuthorization(dc_id=dc_id))
            await sess.invoke(raw.functions.auth.ImportAuthorization(id=exported.id, bytes=exported.bytes))
        return sess

    async def _dl_worker(worker_idx: int) -> None:
        nonlocal downloaded_bytes, last_dl_prog_ts, first_error, fallback_needed
        while True:
            if cancel_event and cancel_event.is_set():
                first_error = asyncio.CancelledError("ডাউনলোড বাতিল করা হয়েছে।")
                return
            try:
                part_idx = part_queue.get_nowait()
            except asyncio.QueueEmpty:
                return

            offset = part_idx * chunk_size
            last_err: Optional[Exception] = None
            n_sess = max(1, len(sessions))

            for attempt in range(6):
                if first_error is not None:
                    return
                sess = sessions[(worker_idx + attempt) % n_sess]
                try:
                    res = await asyncio.wait_for(
                        sess.invoke(
                            raw.functions.upload.GetFile(
                                location=location,
                                offset=offset,
                                limit=chunk_size,
                            ),
                            sleep_threshold=15,
                        ),
                        timeout=12.0,
                    )
                    if isinstance(res, raw.types.upload.FileCdnRedirect):
                        fallback_needed = True
                        first_error = RuntimeError("CDN redirect fallback")
                        return
                    if not isinstance(res, raw.types.upload.File):
                        raise RuntimeError(f"অপ্রত্যাশিত GetFile রেসপন্স: {type(res)}")

                    data = res.bytes
                    os.pwrite(fd, data, offset)

                    should_emit = False
                    async with progress_lock:
                        downloaded_bytes = min(file_size, downloaded_bytes + len(data))
                        curr = downloaded_bytes
                        now = asyncio.get_running_loop().time()
                        if curr >= file_size or (now - last_dl_prog_ts) >= 0.8:
                            last_dl_prog_ts = now
                            should_emit = True
                    if progress and should_emit:
                        progress(curr, file_size)
                    last_err = None
                    break
                except Exception as exc:
                    last_err = exc
                    await asyncio.sleep(0.05 if attempt == 0 else min(0.25 * attempt, 1.5))

            if last_err is not None and first_error is None:
                first_error = last_err
                return

    try:
        async with client.get_file_semaphore:
            if needs_import:
                first_sess = await _start_media_session(import_auth=True)
                rest = await asyncio.gather(
                    *[_start_media_session(import_auth=False) for _ in range(num_sessions - 1)]
                )
                sessions = [first_sess, *rest]
            else:
                sessions = list(
                    await asyncio.gather(*[_start_media_session(import_auth=False) for _ in range(num_sessions)])
                )

            workers = [
                asyncio.create_task(_dl_worker(i))
                for i in range(total_workers)
            ]
            await asyncio.gather(*workers)

        if fallback_needed:
            raise RuntimeError("CDN redirect")
        if first_error is not None:
            raise first_error

        elapsed = max(0.01, time.monotonic() - t_start)
        logger.info(
            "✅ Fast download সম্পন্ন: %.1f MB in %.1fs (%.2f MB/s)",
            file_size / (1024 * 1024),
            elapsed,
            (file_size / (1024 * 1024)) / elapsed,
        )
        return dest_path

    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("Fast download ফলব্যাক হচ্ছে (%s)...", exc)
        # যদি ক্যাশড auth_key অকার্যকর হয়ে থাকে তবে ক্যাশ মুছে ফেলা
        cache = getattr(client, "_dc_auth_cache", None)
        if isinstance(cache, dict):
            cache.pop((dc_id, test_mode), None)
        try:
            os.close(fd)
            fd = -1
        except OSError:
            pass
        if os.path.isfile(dest_path):
            try:
                os.remove(dest_path)
            except OSError:
                pass
        res = await client.download_media(message, file_name=dest_path, progress=progress)
        return res
    finally:
        _ACTIVE_TRANSFERS["down"] = max(0, _ACTIVE_TRANSFERS["down"] - 1)
        await asyncio.gather(*(s.stop() for s in sessions), return_exceptions=True)
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
