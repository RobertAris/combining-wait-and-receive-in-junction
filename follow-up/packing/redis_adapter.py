"""Use the verified Redis epoch supervisor with the same placement controller."""
import importlib.util
from pathlib import Path
path=Path(__file__).resolve().parents[1]/'redis/campaign.py'
spec=importlib.util.spec_from_file_location('redis_receivers',path)
module=importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
receiver=module.receiver
