#!/usr/bin/env python3
"""Fail-closed Azure CLI for ops session and managed-command acceptance."""

import json
import os
from pathlib import Path
import sys

path=Path(os.environ["OPS_AZ_DB"])
db=json.loads(path.read_text())
args=sys.argv[1:]
with Path(os.environ["OPS_AZ_LOG"]).open("a") as log:
    log.write(json.dumps({"directory":os.environ.get("AZURE_CONFIG_DIR"),"args":args})+"\n")

def flag(name):
    return args[args.index(name)+1]

value={}
if args[:2]==["vm","list"]:
    value=[db["vm"]]
elif args[:2]==["vm","get-instance-view"]:
    value={"instanceView":{"statuses":[{"code":"PowerState/"+db["power"],"time":db["started"]}]}}
elif args[:2]==["vm","deallocate"]:
    db["power"]="deallocated"
elif args[:2]==["vm","start"]:
    db["power"]="running"
elif args[:3]==["vm","run-command","create"]:
    # Without --location the CLI reads the resource group, and the host operator roles have no right to that.
    if "--location" not in args:sys.exit(94)
    db["commands"][flag("--name")]=flag("--script")
elif args[:3]==["vm","run-command","delete"]:
    del db["commands"][flag("--name")]
elif args[:3]==["vm","run-command","show"]:
    script=db["commands"][flag("--name")]
    if "sfctl status" in script:output=json.dumps(db["kit"])
    elif "sfctl health" in script:output=json.dumps({"healthy":True,"checks":{"compose":True}})
    elif "sf-host-agent recipient" in script:output=db["recipient"]
    elif "backup.sh --reason pre-stop" in script:
        db["kit"]["last-backup"].update(pre_stop="true",stop_operation_id="100-1")
        output=""
    elif "set-backup-credential" in script:output=""
    else:sys.exit(91)
    value={"instanceView":{"executionState":"Succeeded","exitCode":0,"output":output,"error":""}}
elif args[:3]==["storage","blob","list"]:
    value=[{"name":name,"properties":{"contentLength":len(json.dumps(data)),"creationTime":db["started"]}} for name,data in db["blobs"].items()]
elif args[:3]==["storage","blob","upload"]:
    name=flag("--name")
    if name in db["blobs"]:sys.exit(92)
    db["blobs"][name]=json.loads(Path(flag("--file")).read_text())
elif args[:3]==["storage","blob","download"]:
    Path(flag("--file")).write_text(json.dumps(db["blobs"][flag("--name")]))
elif args[:3]==["storage","container","generate-sas"]:
    value="sig=fixture-sas&se=2026-12-07T11:55:00Z"
elif args[:2]==["account","get-access-token"]:
    value={"accessToken":"fixture"}
else:
    sys.exit(93)
path.write_text(json.dumps(db))
print(json.dumps(value))
