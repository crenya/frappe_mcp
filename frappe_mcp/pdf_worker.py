"""Reads one PDF in a process of its own, with limits on memory and time.

A PDF from outside (a supplier's bill, a customer's order) can be made so that reading it takes all the
memory or never ends. Here that ends this small process, not the site's web worker.

`read` starts it; the rest runs inside it. The file must not import frappe: it runs without a site.
"""

import base64
import io
import json
import os
import subprocess
import sys

MEMORY_BYTES = 1024 * 1024 * 1024  # held by Linux; macOS does not apply it, the time limit still counts
SECONDS = 30
MAX_IMAGE_SIDE = 2000
IMAGE_TYPES = {
	".png": "image/png",
	".jpg": "image/jpeg",
	".jpeg": "image/jpeg",
	".gif": "image/gif",
	".webp": "image/webp",
}


def read(content: bytes, *, memory=MEMORY_BYTES, seconds=SECONDS, **options) -> dict:
	"""The PDF's pages as text (or scans), or {"error": "limit" | "unreadable" | "password" | "range"}."""
	command = [sys.executable, "-I", os.path.abspath(__file__), json.dumps({"memory": memory, **options})]
	try:
		done = subprocess.run(command, input=content, capture_output=True, timeout=seconds, check=False)
	except subprocess.TimeoutExpired:
		return {"error": "limit"}
	try:
		return json.loads(done.stdout)
	except ValueError:  # it was stopped before it could answer
		return {"error": "limit"}


def shrink_image(data: bytes, mime: str) -> tuple[bytes, str]:
	"""The image as is, or scaled down and re-encoded as JPEG when large."""
	from PIL import Image

	with Image.open(io.BytesIO(data)) as img:
		if max(img.size) > MAX_IMAGE_SIDE or len(data) > 1024 * 1024:
			img.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE))
			out = io.BytesIO()
			img.convert("RGB").save(out, format="JPEG", quality=85)
			return out.getvalue(), "image/jpeg"
	return data, mime


def _pages(content, first, last, max_pages, max_chars, min_text, max_images):
	from pypdf import PdfReader

	try:
		reader = PdfReader(io.BytesIO(content))
		if reader.is_encrypted and not reader.decrypt(""):
			return {"error": "password"}
		count = len(reader.pages)
	except MemoryError:
		raise
	except Exception:
		return {"error": "unreadable"}
	if first > max(count, 1):
		return {"error": "range", "page_count": count}

	selected = range(first - 1, min(last or count, count, first + max_pages - 1))
	texts, used = [], 0
	for i in selected:
		try:
			text = reader.pages[i].extract_text() or ""
		except MemoryError:
			raise
		except Exception:
			text = ""
		text = text[: max(0, max_chars - used)]
		used += len(text)
		texts.append({"page": i + 1, "text": text})
	result = {"page_count": count, "pages": texts, "truncated": used >= max_chars}
	if sum(len(t["text"].strip()) for t in texts) < min_text:
		# scanned PDF: the page scans, for the model to read
		result["images"] = _scans(reader, selected, max_images)
	return result


def _scans(reader, selected, most):
	images = []
	for i in selected:
		try:
			for image in reader.pages[i].images:
				if len(images) >= most:
					return images
				mime = IMAGE_TYPES.get(os.path.splitext(image.name or "")[1].lower(), "image/png")
				try:
					data, mime = shrink_image(image.data, mime)
				except MemoryError:
					raise
				except Exception:
					continue
				images.append({"data": base64.b64encode(data).decode(), "mimeType": mime})
		except MemoryError:
			raise
		except Exception:  # a page whose images cannot be listed
			continue
	return images


def _limit_memory(memory):
	try:
		import resource

		resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
	except (ImportError, OSError, ValueError):  # not on this system
		pass


def main():
	options = json.loads(sys.argv[1])
	_limit_memory(options.pop("memory"))
	try:
		result = _pages(sys.stdin.buffer.read(), **options)
	except MemoryError:
		result = {"error": "limit"}
	sys.stdout.write(json.dumps(result))


if __name__ == "__main__":
	main()
