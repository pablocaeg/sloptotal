"""Child process for document extraction: reads the file from stdin, writes
JSON {"text"} or {"error"} to stdout. Run by documents.extract_document_text_isolated
with a time limit; it sets its own memory limit first."""

import json
import sys


def main() -> None:
    try:
        import resource

        from app.documents import EXTRACT_MEMORY_BYTES

        resource.setrlimit(
            resource.RLIMIT_AS, (EXTRACT_MEMORY_BYTES, EXTRACT_MEMORY_BYTES)
        )
    except (ImportError, ValueError, OSError):
        pass
    from app.documents import extract_document_text

    filename = sys.argv[1] if len(sys.argv) > 1 else ""
    data = sys.stdin.buffer.read()
    try:
        out = {"text": extract_document_text(filename, data)}
    except ValueError as exc:
        out = {"error": str(exc)}
    except MemoryError:
        out = {"error": "That document is too large to read."}
    except Exception:
        out = {"error": "Could not read that document."}
    sys.stdout.write(json.dumps(out))


if __name__ == "__main__":
    main()
