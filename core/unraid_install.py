"""Render host-specific disk bindings. Read the host's mountinfo on stdin."""

import argparse
import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

from core.config import DISK
from core.unraid_mounts import INVENTORY, array_mounts


def compose_override(disks, writable=False):
    service = {
        "environment": {INVENTORY: ",".join(path.name for path in disks),
                        "JELLYCACHE_WRITE_MODE": "apply" if writable else "preview"},
        "volumes": [
            {"type": "bind", "source": str(path), "target": str(path),
             "read_only": not writable, "bind": {"create_host_path": False}}
            for path in disks
        ],
    }
    service["volumes"].append({"type": "bind", "source": "/mnt/${JELLYCACHE_POOL:-cache}",
                               "target": "/mnt/${JELLYCACHE_POOL:-cache}", "read_only": not writable,
                               "bind": {"create_host_path": False}})
    if writable:
        service["environment"]["JELLYCACHE_HOST_PROC"] = "/host/proc"
        service["volumes"].append({"type": "bind", "source": "/proc", "target": "/host/proc", "read_only": True})
    # JSON is a YAML subset accepted by Docker Compose.
    return json.dumps({"services": {"jellycache": service}}, indent=2)


def unraid_template(disks, source, writable=False):
    root = ET.parse(source).getroot()
    if root.tag != "Container" or root.findtext("Name") != "jellycache-d":
        raise ValueError("Expected a jellycache-d Unraid container template")
    mode = "rw" if writable else "ro"
    for node in root.findall("Config"):
        target = node.get("Target", "")
        path = Path(target)
        if target == "/mnt" and node.get("Name") == "Host mounts":
            root.remove(node)
        elif target in ("/host/proc", "JELLYCACHE_HOST_PROC"):
            root.remove(node)
        elif node.get("Type") == "Path" and path.parent == Path("/mnt") and DISK.fullmatch(path.name):
            if (node.text or node.get("Default")) != target:
                raise ValueError(f"Existing mapping for {target} points to a different host path")
            root.remove(node)
        elif node.get("Name") == "NVMe pool" and node.get("Type") == "Path":
            node.set("Mode", mode)
        elif target in {INVENTORY, "JELLYCACHE_WRITE_MODE"} and node.get("Type") == "Variable":
            root.remove(node)
    # Refresh required bind metadata in templates from earlier installations.
    base = ET.parse(Path(__file__).resolve().parents[1] / "templates/jellycache-d.xml")
    existing = {node.get("Target") for node in root.findall("Config")}
    for node in base.findall("Config"):
        if node.get("Target") in {"/host-mountinfo", "JELLYCACHE_MOUNTINFO", "/mnt/user"} and node.get("Target") not in existing:
            root.append(node)
    if writable:
        node = ET.SubElement(root, "Config", Name="Host process information", Target="/host/proc",
                             Default="/proc", Mode="ro", Type="Path", Display="advanced", Required="true")
        node.text = "/proc"
        node = ET.SubElement(root, "Config", Name="Host proc path", Target="JELLYCACHE_HOST_PROC",
                             Default="/host/proc", Type="Variable", Display="advanced", Required="true")
        node.text = "/host/proc"
    for disk in disks:
        node = ET.SubElement(root, "Config", Name=f"Array disk {disk.name[4:]}", Target=str(disk),
                             Default=str(disk), Mode=mode, Type="Path", Display="advanced", Required="true")
        node.text = str(disk)
    names = ",".join(path.name for path in disks)
    node = ET.SubElement(root, "Config", Name="Detected array disks", Target=INVENTORY,
                         Default=names, Type="Variable", Display="advanced", Required="true")
    node.text = names
    write_mode = "apply" if writable else "preview"
    node = ET.SubElement(root, "Config", Name="Media access", Target="JELLYCACHE_WRITE_MODE",
                         Default=write_mode, Type="Variable", Display="advanced", Required="true")
    node.text = write_mode
    params = root.find("ExtraParams")
    if params is None:
        params = ET.SubElement(root, "ExtraParams")
    flags = (params.text or "").split()
    for flag in ("--read-only", "--security-opt=no-new-privileges", "--cap-drop=ALL",
                 "--cap-add=CHOWN", "--cap-add=DAC_OVERRIDE", "--cap-add=FOWNER",
                 "--tmpfs=/tmp:rw,noexec,nosuid,nodev,size=16m"):
        if flag not in flags:
            flags.append(flag)
    params.text = " ".join(flags)
    ET.indent(root, space="  ")
    return ET.tostring(root, encoding="unicode", xml_declaration=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("format", choices=["compose", "template"])
    parser.add_argument("--template", type=Path)
    parser.add_argument("--enable-writes", action="store_true")
    args = parser.parse_args()
    disks = array_mounts(sys.stdin)
    if not disks:
        parser.exit(1, "No mounted Unraid array data disks found. Start the array and retry.\n")
    print("Detected " + ", ".join(map(str, disks)), file=sys.stderr)
    if args.format == "compose":
        print(compose_override(disks, args.enable_writes))
    elif args.template:
        print(unraid_template(disks, args.template, args.enable_writes))
    else:
        parser.error("template output needs an input --template")


if __name__ == "__main__":
    main()
