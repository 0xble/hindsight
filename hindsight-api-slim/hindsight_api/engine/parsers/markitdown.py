"""Markitdown parser implementation."""

import asyncio
import codecs
import importlib.util
import logging
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO

from hindsight_api.config import DEFAULT_FILE_PARSER_MARKITDOWN_OCR_PROMPT, get_config

from ..azure_entra import sync_openai_api_key
from ..providers.openai_compatible_headers import with_openai_compatible_user_agent
from .base import FileParser, NoExtractableContentError

if TYPE_CHECKING:
    from markitdown import MarkItDown, StreamInfo

logger = logging.getLogger(__name__)

# Extensions whose markitdown converters decode the raw bytes as text. markitdown
# samples only the first chunk for charset detection, so a UTF-8 file with a long
# ASCII-only prefix is mis-detected as ASCII; the JSON/ipynb converter then crashes
# decoding the first multibyte byte. Passing an explicit UTF-8 hint when the bytes
# are valid UTF-8 sidesteps the faulty detection without affecting other encodings.
_TEXT_EXTENSIONS = {
    ".json",
    ".jsonl",
    ".ipynb",
    ".txt",
    ".text",
    ".md",
    ".markdown",
    ".csv",
    ".html",
    ".htm",
}


@dataclass(frozen=True)
class MarkitdownOcrOptions:
    """OpenAI-compatible OCR options passed through to MarkItDown."""

    # Keep this typed as object so the OpenAI SDK import stays lazy for non-OCR users.
    llm_client: object
    llm_model: str
    llm_prompt: str


def _validate_ocr_config(*, api_key: str | None, base_url: str | None, model: str | None) -> None:
    """Raise if OCR is enabled without the settings it needs.

    Split out of the client construction so it can run at parser construction time
    (i.e. at startup) while the SDK import stays lazy.
    """
    if not model or not model.strip():
        raise ValueError(
            "Markitdown OCR is enabled but no model is configured. "
            "Set HINDSIGHT_API_FILE_PARSER_MARKITDOWN_OCR_MODEL to an OpenAI-compatible OCR/vision model "
            "with image-input support."
        )
    if not api_key:
        raise ValueError(
            "Markitdown OCR is enabled but no API key is configured. "
            "Set HINDSIGHT_API_FILE_PARSER_MARKITDOWN_OCR_API_KEY."
        )
    if not base_url or not base_url.strip():
        raise ValueError(
            "Markitdown OCR is enabled but no base URL is configured. "
            "Set HINDSIGHT_API_FILE_PARSER_MARKITDOWN_OCR_BASE_URL to an OpenAI-compatible OCR/vision endpoint."
        )


class MarkitdownParser(FileParser):
    """
    Markitdown file parser.

    Uses Microsoft's markitdown library to convert various file formats
    to markdown including PDF, Office docs, images with optional OCR,
    audio, HTML.

    Supported formats:
    - PDF (.pdf)
    - Word (.docx, .doc)
    - PowerPoint (.pptx, .ppt)
    - Excel (.xlsx, .xls)
    - Images (.jpg, .jpeg, .png) - optional OCR
    - HTML (.html, .htm)
    - Text (.txt, .md)
    - Audio (.mp3, .wav) - with transcription
    """

    def __init__(
        self,
        *,
        ocr_enabled: bool = False,
        ocr_api_key: str | None = None,
        ocr_base_url: str | None = None,
        ocr_model: str | None = None,
        ocr_prompt: str | None = None,
        ocr_default_headers: dict[str, str] | None = None,
    ):
        """Initialize markitdown parser.

        The ``markitdown`` package itself is NOT imported here -- only checked for.
        ``MemoryEngine.initialize()`` constructs this parser eagerly at startup, so
        importing markitdown (which pulls in bs4 -> lxml) cost ~400ms of every server
        start even when no file was ever converted.

        ``find_spec`` answers "is it installed?" without executing the package, so
        registration keeps raising ImportError at exactly the same point as before
        while the import itself is deferred to the first ``convert()`` call.
        """
        if importlib.util.find_spec("markitdown") is None:
            raise ImportError("markitdown package is required for file parsing. Install with: pip install markitdown")

        if ocr_enabled:
            # Validated here, not in _get_markitdown(): these are string checks with
            # no import cost, and a misconfigured OCR deployment should refuse to
            # start rather than boot clean and fail on the first image a user
            # uploads. Deferring the markitdown/openai *imports* is what keeps them
            # off the startup path (see above); the configuration check does not
            # need to move with them.
            _validate_ocr_config(api_key=ocr_api_key, base_url=ocr_base_url, model=ocr_model)

        self._markitdown: "MarkItDown | None" = None
        self._ocr_enabled = ocr_enabled
        # Five fields, not one kwargs dict: the dict's value type is the union of everything in
        # it, so unpacking it into `_build_ocr_options` checked every parameter against that union
        # instead of against its own declared type -- the call is the one place these values are
        # constrained, and routing it through a bag was what made that check meaningless.
        self._ocr_api_key = ocr_api_key
        self._ocr_base_url = ocr_base_url
        self._ocr_model = ocr_model
        self._ocr_prompt = ocr_prompt
        self._ocr_default_headers = ocr_default_headers

    def _get_markitdown(self) -> "MarkItDown":
        """Build the MarkItDown instance on first use (see __init__ for why)."""
        if self._markitdown is None:
            from markitdown import MarkItDown

            if self._ocr_enabled:
                ocr_options = self._build_ocr_options(
                    api_key=self._ocr_api_key,
                    base_url=self._ocr_base_url,
                    model=self._ocr_model,
                    prompt=self._ocr_prompt,
                    default_headers=self._ocr_default_headers,
                )
                # Raster evidence must be the provider description, not the
                # ImageConverter's metadata + Markdown wrapper. Keep the normal
                # converter selection and existing string result shape.
                from markitdown import PRIORITY_SPECIFIC_FILE_FORMAT, DocumentConverter, DocumentConverterResult
                from markitdown.converters import ImageConverter

                class OcrImageConverter(ImageConverter):
                    def convert(
                        self, file_stream: BinaryIO, stream_info: "StreamInfo", **kwargs: Any
                    ) -> DocumentConverterResult:
                        description = self._get_llm_description(
                            file_stream,
                            stream_info,
                            client=kwargs["llm_client"],
                            model=kwargs["llm_model"],
                            prompt=kwargs.get("llm_prompt"),
                        )
                        return DocumentConverterResult(markdown=description or "")

                class OcrMarkItDown(MarkItDown):
                    def register_converter(
                        self, converter: DocumentConverter, *, priority: float = PRIORITY_SPECIFIC_FILE_FORMAT
                    ) -> None:
                        # Replace the native raster route, not just its first
                        # attempt: metadata must not bypass admission on fallback.
                        if isinstance(converter, ImageConverter):
                            converter = OcrImageConverter()
                        super().register_converter(converter, priority=priority)

                self._markitdown = OcrMarkItDown(
                    llm_client=ocr_options.llm_client,
                    llm_model=ocr_options.llm_model,
                    llm_prompt=ocr_options.llm_prompt,
                )
            else:
                self._markitdown = MarkItDown()
        return self._markitdown

    def _build_ocr_options(
        self,
        *,
        api_key: str | None,
        base_url: str | None,
        model: str | None,
        prompt: str | None,
        default_headers: dict[str, str] | None,
    ) -> MarkitdownOcrOptions:
        """Build MarkItDown options for OpenAI-compatible image OCR.

        The configuration was already checked in ``__init__``; what is left here is
        the part that genuinely has to be deferred — importing the OpenAI SDK and
        constructing the client.
        """
        assert api_key and model is not None and base_url is not None  # guaranteed by _validate_ocr_config

        try:
            from openai import OpenAI
        except ImportError as e:
            raise RuntimeError("openai package is required when Markitdown OCR is enabled.") from e

        # A kwargs BAG, assembled conditionally below. Inferred, its value type is the union of
        # everything in it, so the `**` unpack is checked as if every key could be every type --
        # one diagnostic per parameter of the callee, none of them real.
        client_kwargs: dict[str, Any] = {
            "api_key": sync_openai_api_key(api_key),
            "base_url": base_url.strip(),
            "default_headers": with_openai_compatible_user_agent(default_headers),
            # Reuse the existing server retry budget; the SDK discards a failed
            # httpcore connection before retrying TLS/connect/read errors.
            "max_retries": get_config().llm_max_retries,
        }

        return MarkitdownOcrOptions(
            # Sync client on purpose: markitdown's image captioning calls
            # client.chat.completions.create() synchronously and has no async API.
            # It only ever runs inside convert()'s executor thread, never on the loop.
            llm_client=OpenAI(**client_kwargs),
            llm_model=model.strip(),
            llm_prompt=prompt or DEFAULT_FILE_PARSER_MARKITDOWN_OCR_PROMPT,
        )

    async def convert(self, file_data: bytes, filename: str) -> str:
        """Parse file to markdown using markitdown."""
        if self._ocr_enabled and Path(filename).suffix.lower() == ".pdf":
            from .pdf_ocr import PDF_OCR_LIMITS, PdfOcrConfig, convert_pdf

            return await convert_pdf(
                file_data,
                filename,
                PdfOcrConfig.model_validate(
                    {
                        "api_key": self._ocr_api_key,
                        "base_url": self._ocr_base_url,
                        "model": self._ocr_model,
                        "prompt": self._ocr_prompt,
                        "default_headers": self._ocr_default_headers,
                        "max_retries": get_config().llm_max_retries,
                    }
                ),
                PDF_OCR_LIMITS,
            )
        # markitdown is synchronous, so we run it in executor to avoid blocking
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(None, self._convert_sync, file_data, filename)

    def _convert_sync(self, file_data: bytes, filename: str) -> str:
        """Synchronous parsing (runs in thread pool)."""
        if self._is_image_file(filename) and not self._ocr_enabled:
            raise RuntimeError(
                "Image OCR is not enabled for the markitdown parser. "
                "Set HINDSIGHT_API_FILE_PARSER_MARKITDOWN_OCR_ENABLED=true and configure an OpenAI-compatible "
                "OCR/vision endpoint with image-input support, or choose an OCR-capable parser."
            )

        # Write to temp file (markitdown requires file path)
        with tempfile.NamedTemporaryFile(suffix=Path(filename).suffix, delete=False) as tmp:
            tmp.write(file_data)
            tmp_path = tmp.name

        try:
            # Parse using markitdown, passing an explicit charset hint for text
            # files to avoid markitdown's sample-based (and crash-prone) detection.
            result = self._get_markitdown().convert(tmp_path, stream_info=self._utf8_stream_info(file_data, filename))

            if not result or not result.text_content or not result.text_content.strip():
                raise NoExtractableContentError(f"No content extracted from '{filename}'")

            return result.text_content

        except NoExtractableContentError:
            raise
        except Exception as e:
            logger.error(f"Markitdown parsing failed for {filename}: {e}")
            raise RuntimeError(f"Failed to parse '{filename}': {e}") from e

        finally:
            # Clean up temp file
            try:
                Path(tmp_path).unlink()
            except Exception:
                pass

    @staticmethod
    def _utf8_stream_info(file_data: bytes, filename: str) -> "StreamInfo | None":
        """Return a UTF-8 charset hint for text files that decode cleanly as UTF-8.

        Returns None for binary files or non-UTF-8 text so markitdown falls back
        to its own detection.
        """
        if Path(filename).suffix.lower() not in _TEXT_EXTENSIONS:
            return None
        try:
            # file_data may arrive as a non-``bytes`` buffer (e.g. a memoryview or
            # a native/Rust-backed buffer object) that has no ``.decode``; coerce
            # through the buffer protocol before the UTF-8 probe. The ``tmp.write``
            # in the caller already relies only on the same buffer protocol.
            data = bytes(file_data)
            data.decode("utf-8")
        except UnicodeDecodeError:
            return None
        from markitdown import StreamInfo

        # ``utf-8-sig`` drops a leading byte-order mark (Windows Notepad writes one);
        # plain ``utf-8`` would keep it as U+FEFF at the start of the text.
        return StreamInfo(charset="utf-8-sig" if data.startswith(codecs.BOM_UTF8) else "utf-8")

    @staticmethod
    def _is_image_file(filename: str) -> bool:
        """Return whether the file type needs OCR to extract useful text."""
        return Path(filename).suffix.lower() in {".jpg", ".jpeg", ".png"}

    def supports(self, filename: str, content_type: str | None = None) -> bool:
        """Check if markitdown supports this file type."""
        # Supported extensions (from markitdown docs)
        supported_extensions = {
            # Documents
            ".pdf",
            ".docx",
            ".doc",
            ".pptx",
            ".ppt",
            ".xlsx",
            ".xls",
            # Images (optional OCR)
            ".jpg",
            ".jpeg",
            ".png",
            # Web
            ".html",
            ".htm",
            # Text
            ".txt",
            ".md",
            ".csv",
            # Audio (with transcription)
            ".mp3",
            ".wav",
        }

        ext = Path(filename).suffix.lower()
        return ext in supported_extensions

    def name(self) -> str:
        """Get parser name."""
        return "markitdown"
