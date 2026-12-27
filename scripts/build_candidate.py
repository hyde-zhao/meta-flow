"""Build a clean local candidate twice, then inspect the installed wheel. Never publish."""

import argparse
import hashlib
import json
import os
import platform
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from pathlib import Path

PREFIX = "meta_flow/_release_rules"
ROOT = Path(__file__).resolve().parents[1]


def sha(data):
    return hashlib.sha256(data).hexdigest()


def dump(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    return sha(path.read_bytes())


def run(*argv, cwd=ROOT, **kwargs):
    return subprocess.check_output(argv, cwd=cwd, **kwargs)


def build(dest, env_dir, project_dir, requirements):
    dest.mkdir(parents=True, exist_ok=False)
    commit = run("git", "rev-parse", "HEAD").decode().strip()
    branch = run("git", "branch", "--show-current").decode().strip()
    epoch = run("git", "log", "-1", "--format=%ct", commit).decode().strip()
    if not branch or run("git", "status", "--porcelain", "--untracked-files=no"):
        raise ValueError("请从干净的已提交分支构建")
    (dest / "head").write_text(commit + "\n")
    (dest / "epoch").write_text(epoch + "\n")
    archive = dest / "source.tar"
    archive.write_bytes(run("git", "archive", "--format=tar", commit))
    env = {**os.environ, "SOURCE_DATE_EPOCH": epoch}
    for key in ("PYTHONPATH", "VIRTUAL_ENV", "META_FLOW_CONTRACT_DIR"):
        env.pop(key, None)
    wheels = []
    for index in (1, 2):
        dist = dest / f"dist{index}"
        with tempfile.TemporaryDirectory() as folder, (dest / f"build{index}").open("wb") as log:
            src = Path(folder)
            with tarfile.open(archive) as files:
                files.extractall(src, filter="data")
            config = tomllib.loads((src / "pyproject.toml").read_text())
            version = config["project"]["version"]
            run(
                sys.executable,
                "-m",
                "meta_flow.release_r5.rule_copies",
                "generate",
                "--version",
                version,
                "--copies-dir",
                src / "src" / PREFIX,
                cwd=src,
                env={**env, "PYTHONPATH": str(src / "src")},
                stderr=log,
            )
            subprocess.run(
                ["uv", "build", "--wheel", "--offline", "--out-dir", dist],
                cwd=src,
                env=env,
                stdout=log,
                stderr=log,
                check=True,
            )
            (wheel,) = dist.glob("*.whl")
            wheels.append(wheel)
    first, second = wheels
    if first.name != second.name or first.read_bytes() != second.read_bytes():
        raise ValueError("两次独立构建不一致")
    digest = sha(first.read_bytes())
    (dest / "digest").write_text(f"{digest}  {first}\n")
    inputs = dump(
        dest / "inputs.json",
        dict(
            commit=commit,
            epoch=epoch,
            archive=sha(archive.read_bytes()),
            wheel=digest,
            branch=branch,
            version=version,
            builder=run("uv", "--version").decode().strip(),
        ),
    )
    if env_dir.exists():
        raise FileExistsError(env_dir)
    run("uv", "venv", "--offline", "--python", sys.executable, env_dir, env=env)
    python = env_dir / "bin/python"
    run("uv", "pip", "install", "--offline", "--python", python, first, env=env)
    deps = dump(
        dest / "dependencies.json",
        dict(
            lock=sha(run("git", "show", commit + ":uv.lock")),
            build=config["build-system"],
            installed=json.loads(
                run(
                    python,
                    "-I",
                    "-c",
                    "import importlib.metadata as m,json;print(json.dumps({d.name:d.version for d in m.distributions()}))",
                    env=env,
                )
            ),
        ),
    )
    environment = dump(
        dest / "environment.json",
        dict(
            python=sys.version,
            machine=platform.machine(),
            platform=platform.platform(),
            implementation=platform.python_implementation(),
        ),
    )
    flags = [
        "--project-dir",
        str(project_dir),
        "--version",
        version,
        "--package-dir",
        str(dest / "distribution"),
        "--embedded-dir",
        str(dest / "embedded"),
        "--branch",
        branch,
        "--commit",
        commit,
        "--build-inputs-digest",
        inputs,
        "--dependencies-digest",
        deps,
        "--verification-env",
        "sha256:" + environment,
        "--json",
    ]
    dump(dest / "flags.json", flags)
    subprocess.run([python, "-I", __file__, "--inspect", first], cwd=dest, env=env, check=True)
    for action in ("check", "preflight"):
        extra = (
            ["--requirements", str(requirements.resolve())]
            if action == "preflight" and requirements
            else []
        )
        result = subprocess.run(
            [env_dir / "bin/mf", "release-r5", action, *flags, *extra],
            cwd=project_dir,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        (dest / (action + ".json")).write_text(result.stdout or result.stderr)
        (dest / (action + ".exit")).write_text(str(result.returncode) + "\n")
        print(action, result.returncode)
        if action == "check" and result.returncode:
            raise ValueError("候选分发核对失败")
    print(digest, first)
    return result.returncode


def inspect(wheel):
    from importlib.metadata import version

    from meta_flow.release_r5 import (
        build_rule_manifest,
        extract_rule_copies,
        write_distribution_entries,
    )

    dest = wheel.parent.parent
    manifest = build_rule_manifest(
        project="meta-flow", rule_version=version("meta-flow"), project_kind="meta-flow"
    )
    files = [entry.file for entry in manifest.entries]
    write_distribution_entries(manifest, dest / "distribution")
    extract_rule_copies(wheel, dest / "embedded", files=files, prefix=PREFIX)
    rows = []
    for entry in manifest.entries:
        a, b = (dest / d / entry.file for d in ("distribution", "embedded"))
        if a.samefile(b) or a.read_bytes() != b.read_bytes():
            raise ValueError(entry.file)
        rows.append(
            dict(role=entry.role, host=entry.host, file=entry.file, sha256=sha(b.read_bytes()))
        )
    dump(dest / "manifest.json", rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--requirements", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--env-dir", type=Path)
    parser.add_argument("--project-dir", type=Path)
    parser.add_argument("--inspect", type=Path)
    args = parser.parse_args()
    if args.inspect:
        inspect(args.inspect.resolve())
    elif args.output and args.env_dir and args.project_dir:
        sys.exit(
            build(
                args.output.resolve(),
                args.env_dir.resolve(),
                args.project_dir.resolve(),
                args.requirements,
            )
        )
    else:
        parser.error("需要 --output、--env-dir、--project-dir")
