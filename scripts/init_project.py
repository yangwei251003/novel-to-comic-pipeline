#!/usr/bin/env python3
"""Initialize a novel-to-comic project from UTF-8 prose or an outline."""

import argparse
import json
import re
import shutil
import sys
import tempfile
from pathlib import Path

from prompt_compiler import ContractError, PACKAGE_ROOT, load_config

DIRECTORIES = ("raw_novel", "01_outline", "02_assets", "03_scripts", "04_output")
TEXT_EXTENSIONS = {".txt", ".md"}


def _natural_key(path):
    return tuple(
        (0, int(part)) if part.isdigit() else (1, part.casefold())
        for part in re.split(r"([0-9]+)", path.name)
    )


def _collect_inputs(inputs):
    result = []
    names = set()
    for candidate in inputs:
        input_path = Path(candidate).expanduser().resolve(strict=True)
        if input_path.is_dir():
            files = sorted(
                (
                    path.resolve(strict=True)
                    for path in input_path.iterdir()
                    if path.is_file() and path.suffix.lower() in TEXT_EXTENSIONS
                ),
                key=lambda path: (_natural_key(path), path.name),
            )
            if not files:
                raise ContractError(f"No .txt or .md files in {input_path}")
        else:
            files = [input_path]
        for source in files:
            if not source.is_file() or source.suffix.lower() not in TEXT_EXTENSIONS:
                raise ContractError(f"Expected a .txt or .md file: {source}")
            if source.name.casefold() in names:
                raise ContractError(f"Duplicate input filename: {source.name}")
            content = source.read_bytes()
            try:
                decoded = content.decode("utf-8-sig")
            except UnicodeError as error:
                raise ContractError(f"Input is not UTF-8: {source}") from error
            if not decoded.strip() or "\0" in decoded:
                raise ContractError(f"Input is empty or contains a null character: {source}")
            names.add(source.name.casefold())
            result.append((source.name, content))
    if not result:
        raise ContractError("Provide at least one input file or directory")
    return result


def init_project(project, inputs, config=None):
    target = Path(project).expanduser().resolve()
    if target.exists():
        raise ContractError(f"Project path already exists: {target}")
    sources = _collect_inputs(inputs)
    config_path = Path(config).expanduser().resolve() if config else (
        PACKAGE_ROOT / "templates" / "project_config.yaml"
    )
    load_config(config_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    # The working directory is created next to the project so a rename on the
    # same volume can publish the finished layout as one step.
    with tempfile.TemporaryDirectory(prefix=f".{target.name}-init-", dir=target.parent) as temp:
        staging = Path(temp)
        for folder in DIRECTORIES:
            (staging / folder).mkdir()
        for name, content in sources:
            (staging / "raw_novel" / name).write_bytes(content)
        shutil.copyfile(config_path, staging / "config.yaml")
        state = {"schema_version": 1, "pages": {}}
        (staging / "state.json").write_text(
            json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        if target.exists():
            raise ContractError(f"Project path already exists: {target}")
        staging.rename(target)
    return {"project": str(target), "sources": [f"raw_novel/{name}" for name, _ in sources]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", help="Path for the new project")
    parser.add_argument("--input", dest="inputs", action="append", required=True,
                        help="UTF-8 .txt/.md file or a directory of chapters. Repeat as needed.")
    parser.add_argument("--config", help="Optional project YAML")
    args = parser.parse_args(argv)
    try:
        result = init_project(args.project, args.inputs, args.config)
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8")
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (ContractError, OSError, UnicodeError) as error:
        parser.exit(2, f"Initialization error: {error}\n")


if __name__ == "__main__":
    main()
