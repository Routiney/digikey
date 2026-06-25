import sys
from datetime import datetime
from pathlib import Path

import digikey_ruyipage_download_demo as demo


def has_option(args: list[str], *names: str) -> bool:
    for arg in args:
        for name in names:
            if arg == name or arg.startswith(name + "="):
                return True
    return False


def option_value(args: list[str], name: str, default: str) -> str:
    prefix = name + "="
    for index, arg in enumerate(args):
        if arg.startswith(prefix):
            return arg[len(prefix) :]
        if arg == name and index + 1 < len(args):
            return args[index + 1]
    return default


def main() -> int:
    args = sys.argv[1:]

    if "--help" not in args and "-h" not in args:
        if not has_option(args, "--no-resume"):
            args.append("--no-resume")

        if not has_option(args, "--output-dir"):
            url = option_value(args, "--url", demo.DEFAULT_URL)
            run_id = datetime.now().strftime("%Y%m%d_%H%M%S")
            output_dir = Path("data") / "digikey_ruyipage_fresh" / f"{demo.category_key(url)}_{run_id}"
            args.extend(["--output-dir", str(output_dir)])

            if not has_option(args, "--download-dir"):
                args.extend(["--download-dir", str(output_dir / "downloads")])
        elif not has_option(args, "--download-dir"):
            output_dir = Path(option_value(args, "--output-dir", str(demo.DEFAULT_OUTPUT_DIR)))
            args.extend(["--download-dir", str(output_dir / "downloads")])

    sys.argv = [sys.argv[0], *args]
    return demo.run(demo.parse_args())


if __name__ == "__main__":
    raise SystemExit(main())
