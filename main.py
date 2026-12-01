#!/usr/bin/env python
"""One command: check the version, download what changed, unpack, archive.

    python main.py                # 全自动，默认国服，输出到 docs/
    python main.py --client EN    # 换服务器
"""

import argparse
import sys
from pathlib import Path

from azllive2d import config
from azllive2d.net import NetworkError
from azllive2d.pipeline import Pipeline, PipelineError, PipelineOptions, _human_bytes


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="azllive2d",
        description="Download and unpack AzurLane Live2D dynamic paintings.",
    )
    parser.add_argument(
        "--client",
        default=config.DEFAULT_CLIENT,
        choices=config.client_names(),
        help="game server to read assets from (default: %(default)s)",
    )
    parser.add_argument(
        "--output",
        default=str(config.DEFAULT_OUTPUT_DIR),
        help="output directory that receives <ship>/<skin>/ folders and index.json",
    )
    parser.add_argument(
        "--cache",
        default=str(config.DEFAULT_CACHE_DIR),
        help="cache directory for downloaded bundles and hash lists",
    )
    parser.add_argument("--jobs", type=int, default=8, help="parallel downloads (default: %(default)s)")
    parser.add_argument(
        "--force",
        action="store_true",
        help="re-unpack every skin even when it looks up to date "
        "(bundles already in the cache are not downloaded again)",
    )
    args = parser.parse_args(argv)

    options = PipelineOptions(
        client=args.client,
        output_dir=Path(args.output),
        cache_dir=Path(args.cache),
        jobs=args.jobs,
        force=args.force,
    )
    try:
        summary = Pipeline(options).run()
    except (NetworkError, PipelineError) as exc:
        print("error: {}".format(exc), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130

    return print_summary(summary)


def print_summary(summary) -> int:
    """Print the closing report; returns a non-zero exit code on failures."""
    print()
    for label, value in (
        ("client", summary.client),
        ("assets version", summary.assets_version),
        (
            "downloaded",
            "{} file(s), {}".format(
                summary.downloaded_files, _human_bytes(summary.downloaded_bytes)
            ),
        ),
        (
            "cache",
            "{} file(s), {}".format(summary.cache_files, _human_bytes(summary.cache_bytes)),
        ),
        ("skins updated", summary.updated_skins),
        ("skins unchanged", summary.reused_skins),
        ("skins removed", summary.removed_skins),
    ):
        print("{:<19}{}".format(label + ":", value))
    print("unmatched bundles: {} (non-ship paintings)".format(len(summary.unmatched)))
    if summary.failures:
        print("failures: {}".format(len(summary.failures)))
        for path, error in summary.failures[:10]:
            print("  - {}: {}".format(path, error))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
