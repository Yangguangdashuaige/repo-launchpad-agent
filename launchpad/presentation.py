"""Read bounded Open XML slide text and retain the original artifact."""
import hashlib
import io
import posixpath
import re
import zipfile
from xml.etree import ElementTree as ET

from .spec import LaunchError, require


MAX_BYTES = 512 * 1024
P = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"
CT = "{http://schemas.openxmlformats.org/package/2006/content-types}"


def inspect(data):
    require(0 < len(data) <= MAX_BYTES, "PPTX 超过文件预算。")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            members = archive.infolist()
            require(len(members) <= 1024 and len(set(archive.namelist())) == len(members)
                    and sum(m.file_size for m in members) <= 8 * 1024 * 1024, "PPTX 解包预算或条目无效。")
            def xml(name):
                content = archive.read(name)
                require(b"<!DOCTYPE" not in content.upper() and b"\x00" not in content, "PPTX XML 编码或声明不受支持。")
                return ET.fromstring(content)
            types = {e.get("PartName"): e.get("ContentType", "") for e in xml("[Content_Types].xml").findall(CT + "Override")}
            require(types.get("/ppt/presentation.xml", "").endswith("presentationml.presentation.main+xml"),
                    "缺少 PPTX 主文档类型。")
            require(any(e.get("Type") == R[1:-1] + "/officeDocument" and e.get("TargetMode", "Internal") == "Internal"
                        and e.get("Target", "").lstrip("/") == "ppt/presentation.xml"
                        for e in xml("_rels/.rels").findall(REL + "Relationship")), "缺少 PPTX 包入口。")
            doc = xml("ppt/presentation.xml")
            require(doc.tag == P + "presentation", "PPTX 主文档无效。")
            targets = {e.get("Id"): e.get("Target", "") for e in xml("ppt/_rels/presentation.xml.rels")
                       if e.tag == REL + "Relationship" and e.get("Type") == R[1:-1] + "/slide"
                       and e.get("TargetMode", "Internal") == "Internal"}
            slides = []
            ids = doc.findall(P + "sldIdLst/" + P + "sldId")
            require(0 < len(ids) <= 100, "未找到可验收的幻灯片，或页数超过上限。")
            seen = set()
            for elem in ids:
                target = targets[elem.attrib[R + "id"]]
                path = posixpath.normpath(posixpath.join("ppt", target)).lstrip("/")
                require(path not in seen and re.fullmatch(r"ppt/slides/slide[0-9]+\.xml", path), "无效的幻灯片关系。")
                require(types.get("/" + path, "").endswith("presentationml.slide+xml"), "幻灯片内容类型无效。")
                seen.add(path)
                page = xml(path)
                require(page.tag == P + "sld", "幻灯片 XML 无效。")
                slides.append(path + " " + " ".join(t.text or "" for t in page.iter(A + "t"))[:500])
    except (zipfile.BadZipFile, KeyError, ET.ParseError, RuntimeError, NotImplementedError) as exc:
        raise LaunchError("无法读取 PPTX 的 Open XML 文档。") from exc
    return {"output": "\n".join(slides)[:8000], "slides": len(slides), "bytes": len(data),
            "pptx_sha256": hashlib.sha256(data).hexdigest()}
