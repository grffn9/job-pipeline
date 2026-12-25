"""Scan company career sites for AI/ML and forward-deployed roles."""

import os

# openpyxl switches to lxml wherever it is installed, as python-docx has it here (for the scripts
# of plans_agent.py), and then reads some workbooks differently: a link whose target is computed is
# lost, and the export's check for links that would break misses it. Set before anything imports it.
os.environ["OPENPYXL_LXML"] = "False"
