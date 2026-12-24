"""Exit 1 (stopping the workflow) unless the admin server allows this backend."""
import os, sys, urllib.request

try:
    req = urllib.request.Request(os.environ["FRAME_URL"].rstrip("/") + "/api/gate",
                                 headers={"Authorization": "Bearer " + os.environ["BACKEND_KEY"]})
    urllib.request.urlopen(req, timeout=30)
except Exception as e:
    sys.exit(f"Backend not allowed to run: {e}")
