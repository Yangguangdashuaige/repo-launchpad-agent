"""Durable task lifecycle. Task-generated scripts execute only in disposable containers."""
import hashlib
import json
import ntpath
import os
import shutil
import stat
import time
import zipfile
from contextlib import ExitStack
from pathlib import Path, PurePosixPath, PureWindowsPath
from tempfile import TemporaryDirectory

from . import core_acceptance, release, replay, showcase, snapshots
from .agents import Model
from .evidence import capabilities
from .public_preview import PublicRepository
from .spec import Cancelled, LaunchError, require
from .telemetry import observe, trace_job


def remove_managed(root, child):
    root, child = root.resolve(), child.resolve()
    require(child != root and child.is_relative_to(root), "Cleanup path escaped its workspace")
    if child.is_dir():
        def retry_readonly(function, name, failure):
            if os.name != "nt" or not isinstance(failure[1], PermissionError):
                raise failure[1]
            path = Path(name).resolve()
            require(path.is_relative_to(child), "Read-only cleanup path escaped its workspace")
            path.chmod(stat.S_IWRITE)
            function(name)
        shutil.rmtree(child, onerror=retry_readonly)
    elif child.exists():
        child.unlink()


def safe_unpack(archive, destination, *, omit_links=False, prefix="", stop=lambda: None):
    reserved = getattr(ntpath, "isreserved", lambda part: PureWindowsPath(part).is_reserved())
    with zipfile.ZipFile(archive) as zf:
        entries = zf.infolist()
        if len(entries) > 20_000 or sum(i.file_size for i in entries) > snapshots.MAX_EXPANDED:
            raise snapshots.SnapshotLimit("Repository snapshot exceeds the trial size limit")
        for index, info in enumerate(entries):
            if index % 64 == 0:
                stop()
            name = info.orig_filename
            if prefix:
                require(name.startswith(prefix), "GitHub ZIP 包含固定仓库目录以外的条目。")
                name = name[len(prefix):]
                if not name and info.is_dir():
                    continue
            path = PurePosixPath(name)
            require(path.parts and not path.is_absolute() and not {"..", ".git"}.intersection(p.lower() for p in path.parts)
                    and "\\" not in name and ":" not in name and "\x00" not in name
                    and not any(reserved(part) or part.endswith((".", " ")) for part in path.parts),
                    f"Repository archive contains an unsupported path: {name[:180]}")
            if stat.S_ISLNK(info.external_attr >> 16):
                if omit_links:
                    continue
                raise LaunchError("Repository archive contains an unsupported symlink")
            target = destination.joinpath(*path.parts)
            require(target.resolve().is_relative_to(destination.resolve()), "Repository path escapes workspace")
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as source, target.open("xb") as out:
                    shutil.copyfileobj(source, out)
                if os.name != "nt" and info.external_attr >> 16 & 0o111:
                    target.chmod(0o755)


class Engine:
    def __init__(self, store, emit=lambda *_: None, settings=None):
        self.store, self.emit = store, emit
        self.settings = settings

    def record(self, identity, stage, memory, **detail):
        self.store.update(identity, stage, memory, **detail)
        self.emit(identity, stage, detail)

    def run(self, identity, *, resume=False, pause_after_build=False):
        with self.store.lease(identity), ExitStack() as scopes:
            job = self.store.read(identity)
            legacy_public = (resume and job["stage"] == "showcase_ready" and job["payload"]["mode"] == "model"
                             and job["payload"]["entry"].get("intake") == "public")
            if (job["stage"] in {"delivered", "expired", "showcase_ready", "demo_ready"} and not legacy_public
                    or not resume and job["stage"] != "queued"):
                return job
            if resume:
                self.store.cancellation(identity, False)
            trace = scopes.enter_context(trace_job(self.store.root, job, resumed=resume))
            memory = job["checkpoint"]
            if resume and job["stage"] == "failed":
                for row in memory.get("demo_results", {}).values():
                    if row.get("status") in {"exhausted", "unsupported"} and row["attempts"]:
                        row.setdefault("previous_rounds", []).append(row["attempts"])
                        row.update(attempts=[], status="pending")
            worker = self.store.work(identity)
            payload, entry = job["payload"], job["payload"]["entry"]

            def stop():
                if self.store.read(identity)["cancel"]:
                    raise Cancelled("Cancelled by user")

            trial = replay.Sandbox(f"launchpad-{identity}-trial", stop)
            clean = replay.Sandbox(f"launchpad-{identity}-clean", stop)
            image_tag = f"repo-launchpad/job:{identity}"
            values = os.environ if self.settings is None else self.settings
            mirror = values.get("LAUNCHPAD_OFFICIAL_IMAGES_FROM_ECR") == "1"
            candidate, delivered = worker / "candidate.zip", worker / "delivery.zip"
            old_attempt = int(memory.get("attempt", 0))
            public = entry.get("intake") == "public"
            autonomous = bool(payload.get("core_acceptance")) and payload["mode"] == "model" and not public
            settings = values
            source = worker / "source"
            previous_conditions = {item["code"] for item in memory.pop("missing", [])}
            try:
                stop()
                if public:
                    self.run_public(identity, worker, payload, memory, stop, trace)
                    return self.store.read(identity)
                if not memory.get("source_ready") or not source.is_dir():
                    self.record(identity, "checkout", memory, commit=entry["commit"])
                    with observe("source.checkout"):
                        self.checkout(entry, worker, stop)
                    memory["source_ready"] = True
                    self.record(identity, "source_ready", memory)
                else:
                    trace.add(checkout_reused=True)
                if autonomous:
                    try:
                        trial.docker("version", "--format", "{{.Server.Version}}", timeout=10)
                    except replay.RuntimeFailure:
                        raise core_acceptance.MissingInputs("docker_available") from None
                    if not memory.get("trial_passed") or "core_plan" not in memory:
                        try:
                            model = Model(self.settings)
                        except LaunchError:
                            raise core_acceptance.MissingInputs("model_configuration") from None
                    if "core_plan" not in memory and not pause_after_build:
                        self.record(identity, "core_planning", memory)
                        try:
                            memory["core_plan"] = core_acceptance.design(
                                model, capabilities(source, payload["requirement"]), payload["requirement"],
                                entry.get("acceptance_transitions", []) if not payload["requirement"].strip() else ())
                        except core_acceptance.PlanError as error:
                            memory["core_plan"] = None
                            memory["core_status"] = "unknown"
                            memory["core_plan_error"] = str(error)
                        except LaunchError:
                            raise core_acceptance.MissingInputs("model_connection") from None
                        self.record(identity, "core_planned", memory, plan=memory["core_plan"],
                                    error=memory.get("core_plan_error"))
                    elif memory.get("core_plan"):
                        trace.add(reused_checkpoint=True)
                flow = None
                # Source evidence should remain available even if Docker is not installed.
                for sandbox in (trial, clean):
                    sandbox.down()
                if memory.get("image_id"):
                    try:
                        trial.docker("image", "inspect", memory["image_id"])
                        trace.add(reused_image=True)
                        self.record(identity, "image_reused", memory, image=memory["image_id"])
                    except replay.RuntimeFailure:
                        for key in ("image_id", "candidate_ready", "trial_passed", "trial_results", "core_results", "core_status"):
                            memory.pop(key, None)
                if not memory.get("image_id"):
                    context = source / entry.get("context", ".")
                    platform = []
                    if "release" in entry:
                        self.record(identity, "release_asset", memory, tag=entry["release"]["tag"], sha256=entry["release"]["sha256"])
                        context = release.prepare(entry, self.store.root / "release-cache", worker, stop)
                        platform = ["--platform", "linux/amd64"]
                    dockerfile = context / entry.get("dockerfile", "Dockerfile")
                    require(dockerfile.is_file(), "Pinned project has no catalog Dockerfile")
                    self.record(identity, "building", memory)
                    mirror_args = []
                    if mirror:
                        for base in entry.get("official_bases", []):
                            mirror_args.extend(("--build-context", f"{base}=docker-image://public.ecr.aws/docker/library/{base}"))
                    try:
                        with observe("sandbox.build"):
                            trial.docker("build", "--progress", "plain", *platform, "--network", entry.get("build_network", "none"),
                                         "--label", "io.repo-launchpad=managed", "--tag", image_tag,
                                         *mirror_args, "--file", str(dockerfile), str(context), timeout=600)
                    finally:
                        if "release" in entry:
                            remove_managed(worker, context)
                    memory["image_id"] = trial.docker("image", "inspect", "--format", "{{.Id}}", image_tag)
                    require(memory["image_id"].startswith("sha256:"), "Docker did not return a pinned image ID")
                    self.record(identity, "built", memory, image=memory["image_id"])
                if pause_after_build:
                    self.record(identity, "paused", memory, reason="User requested checkpoint after build")
                    trace.result("paused", phase="built")
                    return self.store.read(identity)

                if not memory.get("relay_id") or not memory.get("candidate_ready"):
                    try:
                        memory["relay_id"] = trial.docker("image", "inspect", "--format", "{{.Id}}", replay.RELAY_IMAGE)
                    except replay.RuntimeFailure:
                        relay_source = f"public.ecr.aws/docker/library/{replay.RELAY_IMAGE}" if mirror else replay.RELAY_IMAGE
                        try:
                            memory["relay_id"] = trial.docker("image", "inspect", "--format", "{{.Id}}", relay_source)
                        except replay.RuntimeFailure:
                            trial.docker("pull", relay_source, timeout=180)
                            memory["relay_id"] = trial.docker("image", "inspect", "--format", "{{.Id}}", relay_source)

                if not memory.get("candidate_ready") or not candidate.is_file():
                    if not memory.get("trial_passed"):
                        try:
                            from .workflow import TrialFlow
                        except ImportError as error:
                            raise LaunchError("缺少 LangGraph 运行依赖，请从 Launchpad.vbs 启动完成首次安装。") from error
                        model = None
                        if payload["mode"] == "model":
                            with observe("model.configure"):
                                model = Model(self.settings)
                            trace.add(model=model.name)
                        flow = TrialFlow(entry, source, payload["requirement"], model, trial, memory["image_id"], memory["relay_id"],
                                         stop, lambda stage, **detail: self.record(identity, stage, memory, **detail))
                        with observe("agent.workflow") as workflow:
                            result = flow.run(self.store.root / "graph.sqlite3", f"{identity}:v1:{memory['image_id']}")
                            if not result.get("passed"):
                                workflow.result("error", route=result.get("route"), reason_code=result.get("failure_code", "trial_failed"))
                        for key in ("deployment", "checks", "attempt", "trial_results", "deploy_repairs", "check_repairs"):
                            if key in result:
                                memory[key] = result[key]
                        require(result.get("passed"), result.get("failure", "试跑流程未完成验收。"))
                        memory["trial_passed"] = True
                        self.record(identity, "workflow_passed", memory)
                    if autonomous and memory.get("core_plan"):
                        plan = memory["core_plan"]
                        former = memory.get("core_results", [])
                        finished = {r["id"] for r in former if r["status"] == "passed"}
                        if (resume and "orca_git" in previous_conditions and not settings.get("LAUNCHPAD_ORCA_TEST_IMAGE")
                                and entry.get("runtime_profile") == "orca_web"):
                            self.record(identity, "core_environment", memory, condition="orca_git")
                            try:
                                from .orca_acceptance import prepare_git_image
                                with observe("core.environment", operation="orca_git"):
                                    memory["core_git_image"] = prepare_git_image(trial, worker, image_tag, identity)
                            except (replay.RuntimeFailure, OSError):
                                raise core_acceptance.MissingInputs("orca_git") from None
                        if memory.get("core_git_image") and not settings.get("LAUNCHPAD_ORCA_TEST_IMAGE"):
                            settings = {**settings, "LAUNCHPAD_ORCA_TEST_IMAGE": memory["core_git_image"]}
                        port = flow.port if flow else None
                        if (port is None and any(s["operation"] in {"http", "http_transition"} and s["id"] not in finished
                                                for scenario in plan["scenarios"] for s in scenario["steps"])):
                            port = trial.up(memory["image_id"], memory["deployment"], memory["relay_id"],
                                            entry.get("runtime_profile", "standard"))
                            replay.verify(port, [], stop)

                        def persist(rows):
                            memory["core_results"] = rows
                            self.record(identity, "core_running", memory, progress=len(rows))

                        self.record(identity, "core_running", memory, reused_steps=len(finished))
                        with observe("agent.core_acceptance", reused_steps=len(finished)) as span:
                            from .workflow import run_core_acceptance
                            memory["core_results"], memory["core_status"] = run_core_acceptance(
                                plan, former, port, trial, memory["image_id"], entry, settings, stop, persist)
                            span.add(outcome=memory["core_status"], passed_checks=sum(r["status"] == "passed" for r in memory["core_results"]))
                        conditions = [r["condition"] for r in memory["core_results"] if r.get("status") == "blocked" and r.get("condition")]
                        if conditions:
                            raise core_acceptance.MissingInputs(*conditions)
                        self.record(identity, "core_reviewed", memory, outcome=memory["core_status"])
                    self.record(identity, "packaging", memory)
                    with observe("bundle.pack"):
                        self.pack(entry, trial, worker, candidate, memory, stop)
                    memory["candidate_ready"] = True
                    self.record(identity, "candidate_ready", memory)

                # Never keep the initial environment as the deliverable. The final
                # smoke test uses the zip's own image and manifest, not source files.
                trial.down()
                self.record(identity, "clean_room", memory)
                with observe("bundle.clean_room") as verification:
                    manifest, port, results = replay.reproduce(candidate, clean)
                    verification.add(checks=len(results), passed_checks=sum(item["passed"] for item in results))
                    if not results or not all(item["passed"] for item in results):
                        verification.result("error", reason_code="clean_room_rejected")
                        raise LaunchError(f"Clean-room replay failed: {json.dumps(results)[:1500]}")
                report = {"repository": manifest["repo"], "commit": manifest["commit"], "image": manifest["image_id"],
                          "mode": payload["mode"], "attempts": memory["attempt"], "trial": memory["trial_results"],
                          "rework": {"deployment": memory.get("deploy_repairs", 0), "checks": memory.get("check_repairs", 0)},
                          "clean_room": results, "checked_at": time.time()}
                if "release" in manifest:
                    report["release"] = manifest["release"]
                if autonomous:
                    report["acceptance"] = self.core_summary(memory)
                runtime = f"http://127.0.0.1:{port}/"
                with observe("showcase.compose") as view:
                    presentation = showcase.from_runtime(entry, source, results)
                    self.attach_core(presentation, memory)
                    view.add(kind=presentation["kind"])
                report["preview_kind"] = presentation["kind"]
                stop()
                # Publish atomically. Keep the candidate for resume if a process
                # dies between file publication and the SQLite state transaction.
                with observe("bundle.publish") as publication_trace:
                    publication = worker / "delivery.partial"
                    with candidate.open("rb") as source_zip, publication.open("wb") as final_zip:
                        while chunk := source_zip.read(1024 * 1024):
                            stop()
                            final_zip.write(chunk)
                    with zipfile.ZipFile(publication, "a", compression=zipfile.ZIP_DEFLATED) as bundle:
                        bundle.writestr("report.json", json.dumps(report, indent=2))
                        showcase.archive_showcase(bundle, presentation)
                    stop()
                    publication.replace(delivered)
                    showcase.write(worker / "preview.html", presentation, runtime)
                    publication_trace.add(bytes=delivered.stat().st_size)
                memory.pop("missing", None)
                memory.update(preview=runtime, showcase=str(worker / "preview.html"), preview_kind=presentation["kind"],
                              bundle=str(delivered), report=report)
                self.record(identity, "delivered", memory, expires=time.time() + payload["ttl"],
                            preview=memory["preview"], bundle=memory["bundle"], resumed=resume or old_attempt > 0)
                trace.result("ok", outcome="delivered", repair_deployment=memory.get("deploy_repairs", 0),
                             repair_checks=memory.get("check_repairs", 0), attempt=memory["attempt"], kind=presentation["kind"],
                             core_state=memory.get("core_status"))
            except core_acceptance.MissingInputs as missing:
                memory["missing"] = [{"code": code, "instruction": core_acceptance.PRECONDITIONS[code]} for code in missing.codes]
                memory["core_status"] = "blocked"
                for sandbox in (trial, clean):
                    if memory.get("image_id"):
                        try:
                            sandbox.down()
                        except replay.RuntimeFailure:
                            pass
                presentation = showcase.from_runtime(entry, source, memory.get("trial_results", []), failed_phase="", waiting=True)
                self.attach_core(presentation, memory)
                try:
                    self.publish_showcase(worker, presentation, memory, stop, filename="acceptance-pending.zip")
                except Cancelled:
                    self.record(identity, "cancelled", memory)
                    trace.result("cancelled", outcome="cancelled")
                except (LaunchError, OSError, ValueError) as error:
                    self.record(identity, "waiting_input", memory, conditions=memory["missing"], showcase_error=type(error).__name__)
                    trace.result("paused", outcome="waiting_input", core_state="blocked", reason_code=missing.codes[0])
                else:
                    self.record(identity, "waiting_input", memory, conditions=memory["missing"])
                    trace.result("paused", outcome="waiting_input", core_state="blocked", reason_code=missing.codes[0])
            except (LaunchError, replay.RuntimeFailure, OSError, ValueError, KeyError, zipfile.BadZipFile, KeyboardInterrupt) as error:
                stage = "cancelled" if isinstance(error, Cancelled) else "paused" if isinstance(error, KeyboardInterrupt) else "failed"
                trace.result("error" if stage == "failed" else stage, outcome=stage,
                             phase=self.store.read(identity)["stage"], error_type=type(error).__name__)
                phase = self.store.read(identity)["stage"]
                self.record(identity, stage, memory, error=str(error)[-2_500:] or "Interrupted")
                for sandbox in () if public else (trial, clean):
                    try:
                        sandbox.down()
                    except replay.RuntimeFailure as cleanup:
                        self.record(identity, stage, memory, cleanup_error=str(cleanup)[-1_000:])
                if stage == "failed" and not public and (worker / "source").is_dir():
                    try:
                        presentation = showcase.from_runtime(entry, worker / "source", memory.get("trial_results", []), failed_phase=phase)
                        self.attach_core(presentation, memory)
                        self.publish_showcase(worker, presentation, memory, stop, filename="documentation.zip")
                    except Cancelled:
                        self.record(identity, "cancelled", memory, error="Cancelled by user")
                        trace.result("cancelled", outcome="cancelled")
                    except (LaunchError, OSError, ValueError, KeyError) as fallback:
                        self.record(identity, stage, memory, showcase_error=type(fallback).__name__)
                    else:
                        self.record(identity, stage, memory, preview_kind="documentation", bundle=memory["bundle"])
                        trace.add(kind="documentation")
            return self.store.read(identity)

    @staticmethod
    def core_summary(memory):
        return {"plan": memory.get("core_plan"), "results": memory.get("core_results", []),
                "status": memory.get("core_status", "unknown"), "missing": memory.get("missing", []),
                "plan_error": memory.get("core_plan_error", "")}

    @classmethod
    def attach_core(cls, presentation, memory):
        if "core_plan" in memory or "core_status" in memory:
            presentation["acceptance"] = cls.core_summary(memory)

    def run_public(self, identity, worker, payload, memory, stop, trace):
        entry = payload["entry"]
        client = PublicRepository(entry["url"])
        if not memory.get("public_pin"):
            self.record(identity, "checkout", memory)
            with observe("source.public_pin") as span:
                memory["public_pin"] = client.pin(stop)
                span.add(commit=memory["public_pin"]["commit"])
            self.record(identity, "source_pinned", memory, commit=memory["public_pin"]["commit"])
        sha = memory["public_pin"]["commit"]
        trace.pin(sha)
        trace.add(commit=sha)
        if payload["mode"] == "model":
            self.run_demo(identity, worker, payload, memory, stop, trace)
            return
        self.record(identity, "showcase_building", memory)
        with observe("source.public_evidence") as span:
            evidence = client.inspect(memory["public_pin"], stop)
            span.add(response_items=len(evidence["files"]))
        with observe("showcase.compose") as view:
            data = showcase.from_public(entry, evidence, None, stop)
            if payload["requirement"]:
                data["limits"].append("自定义运行验收要求未执行，因为没有启动仓库服务。")
            view.add(kind=data["kind"])
        self.publish_showcase(worker, data, memory, stop)
        self.record(identity, "showcase_ready", memory, preview_kind=data["kind"], bundle=memory["bundle"])
        trace.result("ok", outcome="showcase_ready", kind=data["kind"], core_state=memory.get("core_status"))

    def run_demo(self, identity, worker, payload, memory, stop, trace):
        from . import autonomous
        from .demo_runtime import DemoRuntime
        entry = {**payload["entry"], "commit": memory["public_pin"]["commit"]}
        source = worker / "source"
        settings = os.environ if self.settings is None else self.settings
        runtime = DemoRuntime(worker, stop, settings)
        memory.pop("retry_notice", None)
        missing = []
        diagnostic = ""
        transient = False
        def retry_notice(step, attempt, reason):
            seconds = 2 ** attempt
            memory["retry_notice"] = {"step": step, "attempt": attempt, "seconds": seconds, "reason": reason[-350:]}
            self.record(identity, "retrying", memory, **memory["retry_notice"])
            until = time.monotonic() + seconds
            while time.monotonic() < until:
                stop()
                time.sleep(min(.25, max(0, until - time.monotonic())))
        runtime.on_retry = retry_notice
        try:
            try:
                model = Model(settings)
                model.on_retry = retry_notice
                model.timeout = 90  # Generating and reviewing disposable programs can take longer than a settings probe.
            except LaunchError:
                raise core_acceptance.MissingInputs("model_configuration") from None
            trace.add(model=model.name)
            try:
                runtime.docker("version", "--format", "{{.Server.Version}}", timeout=10)
            except replay.RuntimeFailure:
                raise core_acceptance.MissingInputs("docker_available") from None
            if memory.get("demo_results"):
                runtime.cleanup()
            if memory.get("demo_source") != entry["commit"] or not source.is_dir():
                self.record(identity, "checkout", memory, commit=entry["commit"])
                route = self.checkout_demo(entry, worker, stop, model, payload["requirement"], memory)
                memory["demo_source"] = entry["commit"]
                self.record(identity, "source_ready", memory, route=route)
            def record(stage):
                scenarios = []
                for i, goal in enumerate(memory.get("demo_goals", []), 1):
                    result = memory.get("demo_results", {}).get(str(i), {})
                    attempts = result.get("attempts", [])
                    detail = {"id": i, "title": goal["title"], "source": goal["source"],
                              "state": result.get("status", "review" if result.get("unreviewed") else "planned"),
                              "attempts": len(attempts)}
                    if attempts:
                        detail["last_phase"] = attempts[-1].get("phase", "unknown")
                        detail["last_result"] = attempts[-1]["reason"][-500:]
                    if result.get("status") == "exhausted" and result.get("unreviewed"):
                        detail.update(last_phase="review", last_result=result["reason"][-500:])
                    scenarios.append(detail)
                self.record(identity, stage, memory, scenarios=scenarios,
                            **({"capabilities": memory["capability_probe"]} if memory.get("capability_probe") else {}))
            autonomous.run(model, runtime, worker, payload["requirement"], memory, record, stop)
        except autonomous.TransientUnavailable as exc:
            transient = True
            diagnostic = str(exc) + "。稍后可恢复本任务，已有证据已保存。"
        except autonomous.ProviderUnavailable as exc:
            missing.append({"code": "model_connection", "instruction": str(exc) + "。恢复后沿用已保存的验收结果。"})
        except core_acceptance.MissingInputs as exc:
            missing.extend({"code": code, "instruction": core_acceptance.PRECONDITIONS[code]} for code in exc.codes)
        except Cancelled:
            raise
        except (LaunchError, replay.RuntimeFailure, OSError) as exc:
            diagnostic = str(exc)[-1200:]
        rows = memory.get("demo_results", {})
        for key, row in rows.items():
            if row.get("status") == "blocked":
                missing.append({"code": "demo_sample", "scenario": key, "instruction": row["reason"]})
        memory["missing"] = missing
        passed = sum(r.get("status") == "passed" for r in rows.values())
        done = not diagnostic and not missing and bool(passed) and passed == len(memory.get("demo_goals", []))
        stage = "waiting_input" if missing else "paused" if transient else "demo_ready" if done else "failed"
        if transient:
            memory["retry_notice"] = {"reason": diagnostic}
        else:
            memory.pop("retry_notice", None)
        memory["core_status"] = "blocked" if missing else "passed" if done else "incomplete"
        data = showcase.from_demo(entry, memory)
        if diagnostic:
            data["limits"].append(diagnostic)
        self.publish_showcase(worker, data, memory, stop)
        if stage == "demo_ready":
            for i, goal in enumerate(memory["demo_goals"], 1):
                if goal["kind"] != "http" or not any(r["method"] == "GET" for r in goal["requests"]):
                    continue
                attempt = rows[str(i)]["attempts"][-1]
                fixture = worker / f"demo-input-{i}"
                (fixture / "run.sh").write_bytes(attempt["recipe"]["script"].replace("\r\n", "\n").encode())
                ttl = int(payload["ttl"])
                try:
                    with observe("demo.live_preview"):
                        url = runtime.live(attempt["recipe"], goal, source, fixture, ttl, autonomous.assertions)
                except Cancelled:
                    raise
                except (replay.RuntimeFailure, LaunchError, OSError) as exc:
                    data["limits"].append("本机交互入口启动失败，已保存实际运行结果。" + str(exc)[-500:])
                    self.publish_showcase(worker, data, memory, stop)
                    break
                try:
                    stop()
                    memory["preview"] = url
                    if any(r.get("path_fields") for r in goal["requests"]):
                        data["demos"][i - 1]["live_path"] = runtime.live_path
                    showcase.write(worker / "preview.html", data, url)
                    self.store.update(identity, "delivered", memory, expires=time.time() + ttl,
                                      preview_kind=data["kind"], passed=passed)
                except BaseException:
                    runtime.cleanup()
                    raise
                trace.result("ok", outcome="delivered", kind=data["kind"], core_state="passed", passed_checks=passed)
                return
        self.record(identity, stage, memory, passed=passed, conditions=missing, preview_kind=data["kind"])
        trace.result("ok" if done else "paused" if missing or transient else "error", outcome=stage, kind=data["kind"],
                     core_state=memory["core_status"], passed_checks=passed)

    def abandon_pending(self, identity):
        with self.store.lease(identity):
            job = self.store.read(identity)
            if job["stage"] != "waiting_input":
                return False
            self.record(identity, "cancelled", job["checkpoint"], reason="用户停止等待，保留已有证据。")
            return True

    @staticmethod
    def publish_showcase(worker, data, memory, stop, filename="delivery.zip"):
        path, bundle = worker / "preview.html", worker / filename
        partial = bundle.with_suffix(".partial")
        try:
            with observe("showcase.publish") as view:
                with zipfile.ZipFile(partial, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                    showcase.archive_showcase(archive, data, worker)
                    archive.writestr("README.txt", "解压后打开 preview.html。此交付不需要安装模型、Python 或 Docker。\n")
                stop()
                showcase.write(path, data)
                partial.replace(bundle)
                view.add(bytes=bundle.stat().st_size, kind=data["kind"])
            memory.update(showcase=str(path), preview_kind=data["kind"], bundle=str(bundle))
        finally:
            remove_managed(worker, partial)

    def checkout_demo(self, entry, worker, stop, model, requirement, memory):
        from . import autonomous, partial_source
        source = worker / "source"
        def partial(only_if_large):
            def choose(paths, validate):
                return autonomous.ask(model, "You are the repository research agent.",
                    "Select exact paths for ONE representative runnable example matching the request. "
                    "Prefer a self-contained interactive HTML tool with a meaningful input and output when no "
                    "requirement is supplied. Include essential local code/config only. Static references and "
                    "the root README are fetched automatically. Return {paths:[...]}.",
                    {"paths": paths, "requirement": requirement}, validate)
            with TemporaryDirectory(dir=worker) as tmp, observe("source.partial_checkout") as span:
                snap = Path(tmp) / "files.zip"
                manifest = partial_source.acquire(entry, snap, stop, choose, only_if_large=only_if_large)
                if manifest is None:
                    return False
                stage = Path(tmp) / "source"
                safe_unpack(snap, stage, stop=stop)
                stop()
                remove_managed(worker, source)
                self.publish_source(stage, source, stop)
                memory["partial_source"] = manifest
                span.add(bytes=manifest["bytes"], response_items=len(manifest["files"]))
                return True
        route = None
        # GitHub's reported KiB covers Git history, not expanded checkout bytes.
        # Use a tree measurement when near the limit before transferring the archive.
        if memory["public_pin"].get("size_kib", 0) >= snapshots.MAX_EXPANDED // 2048:
            try:
                if partial(True):
                    route = "partial"
            except (Cancelled, autonomous.ProviderUnavailable):
                raise
            except LaunchError:
                pass  # The repository history size is only a hint. Try the fixed archive.
        if not route:
            try:
                route = self.checkout(entry, worker, stop)
            except (snapshots.SnapshotLimit, snapshots.SourceUnavailable) as original:
                memory["whole_checkout_error"] = str(original)[-1200:]
                try:
                    partial(False)
                except (Cancelled, autonomous.ProviderUnavailable):
                    raise
                except (LaunchError, OSError) as exc:
                    raise LaunchError(f"{original}。按需取源也未完成：{exc}") from exc
                route = "partial"
        return route

    def checkout(self, entry, worker, stop):
        git_dir, snap, stage, source = (worker / name for name in ("fetch.git", "source.zip", "source.partial", "source"))
        cache = None
        cached = worker / "source-cache.partial"
        if "release" in entry:
            archive_dir = self.store.root / "release-cache"
            archive_dir.mkdir(exist_ok=True)
            cache = archive_dir / f"docs-v2-{entry['commit']}.zip"
        public = entry.get("intake") == "public"
        for path in ((snap, stage, source) if public else (git_dir, snap, stage, source)):
            remove_managed(worker, path)
        published = False
        try:
            if cache and cache.is_file():
                stage.mkdir()
                try:
                    safe_unpack(cache, stage)
                except (LaunchError, OSError, zipfile.BadZipFile):
                    remove_managed(worker, stage)
                else:
                    stage.replace(source)
                    return
            stage.mkdir()
            if entry.get("intake") == "public":
                def clear_stage():
                    remove_managed(worker, stage)
                    stage.mkdir()
                with observe("source.acquire") as span:
                    route = snapshots.acquire(entry, self.store.root, git_dir, snap, stage, stop, safe_unpack, clear_stage)
                    span.add(route=route)
            else:
                snapshots.git_archive(entry, git_dir, snap, stop)
                safe_unpack(snap, stage)
                route = "git"
            require(stage.resolve().is_relative_to(worker.resolve()) and source.resolve().is_relative_to(worker.resolve()),
                    "Checkout paths escaped workspace")
            self.publish_source(stage, source, stop)
            published = True
            if cache:
                shutil.copyfile(snap, cached)
                cached.replace(cache)
            return route
        finally:
            for path in (git_dir, snap, stage, cached):
                if public and path == git_dir and not published:
                    continue  # An interrupted public fetch may already contain the pinned commit.
                try:
                    remove_managed(worker, path)
                except PermissionError:
                    if not public:
                        raise
                    with observe("source.cleanup", outcome="deferred", reason_code="file_locked"):
                        pass

    @staticmethod
    def publish_source(stage, source, stop):
        for attempt in range(6):
            try:
                stage.replace(source)
                return
            except PermissionError:
                if os.name != "nt" or source.exists():
                    raise
                if attempt == 5:
                    # Windows can lock a directory rename while allowing all files to be read.
                    # The per-job lease excludes readers until source_ready is committed.
                    def copy(src, dest):
                        stop()
                        return shutil.copyfile(src, dest)
                    try:
                        shutil.copytree(stage, source, copy_function=copy)
                    except BaseException:
                        remove_managed(source.parent, source)
                        raise
                    return
                stop()
                time.sleep(.25 * (attempt + 1))

    @staticmethod
    def pack(entry, sandbox, worker, candidate, memory, stop):
        img_tar, partial = worker / "image.tar", worker / "candidate.partial"
        try:
            size = int(sandbox.docker("image", "inspect", "--format", "{{.Size}}", memory["image_id"]))
            unpacked_limit = replay.MAX_UNPACKED_IMAGE[entry.get("runtime_profile", "standard")]
            require(size <= unpacked_limit, f"Image too large to deliver ({size} bytes exceeds the {unpacked_limit}-byte profile limit)")
            sandbox.docker("image", "save", "--output", str(img_tar), memory["image_id"], memory["relay_id"], timeout=180)
            require(img_tar.stat().st_size <= replay.MAX_IMAGE, "Image archive too large to deliver")
            digest = hashlib.sha256()
            with img_tar.open("rb") as source:
                while chunk := source.read(1024 * 1024):
                    stop()
                    digest.update(chunk)
            manifest = {"schema": 1, "repo": entry["url"], "commit": entry["commit"], "image_id": memory["image_id"],
                        "relay_id": memory["relay_id"], "image_sha256": digest.hexdigest(),
                        "deployment": memory["deployment"], "checks": memory["checks"], "launchpad_job": worker.name}
            if "release" in entry:
                manifest["release"] = entry["release"]
                manifest["runtime_profile"] = entry["runtime_profile"]
            with zipfile.ZipFile(partial, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as bundle:
                bundle.write(img_tar, "image.tar")
                bundle.write(Path(replay.__file__), "replay.py")
                bundle.writestr("manifest.json", json.dumps(manifest, indent=2))
                bundle.writestr("README.txt", "Repo Launchpad\n\nOpen preview.html for the guide and recorded checks.\n"
                                "Use Launchpad to replay trusted bundles only.\n"
                                "Extract replay.py and run: python replay.py delivery.zip\n"
                                "Requires Python 3.11+ and Docker Desktop/Engine for the original image architecture.\n"
                                "The image is included. No dependency download or Git checkout is required.\n")
            stop()
            partial.replace(candidate)
        finally:
            for path in (img_tar, partial):
                remove_managed(worker, path)

    def expire(self, identity, force=False):
        with self.store.lease(identity):
            job = self.store.read(identity)
            if job["stage"] != "delivered" or not force and job["expires"] > time.time():
                return False
            with trace_job(self.store.root, job, "preview.reclaim", trigger="manual" if force else "ttl"):
                worker = self.store.work(identity)
                if job["checkpoint"].get("demo_goals"):
                    from .demo_runtime import DemoRuntime
                    DemoRuntime(worker, lambda: None, {}).cleanup()
                else:
                    replay.Sandbox(f"launchpad-{identity}-clean").down()
                for path in (worker / "source", worker / "candidate.zip", worker / "release-context"):
                    remove_managed(worker, path)
                memory = job["checkpoint"]
                if memory.get("showcase"):
                    with zipfile.ZipFile(memory["bundle"]) as archive:
                        showcase.write(Path(memory["showcase"]), showcase.read_archive(archive))
                memory.pop("preview", None)
                self.record(identity, "expired", memory, bundle=memory["bundle"])
            return True
