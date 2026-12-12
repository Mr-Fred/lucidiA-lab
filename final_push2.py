
import os
import subprocess

cwd = '/content/lucidiA-lab'
os.chdir(cwd)

# 1. Fix gemini_triage_adapter.py E402
with open('src/adapters/gemini_triage_adapter.py', 'r') as f:
    text = f.read()

text = text.replace('DEFAULT_GEMINI_MODEL = "gemini-3.8-flash"\n', '')
text = text.replace('DEFAULT_OLLAMA_MODEL = "gemma4"\n', '')
text = text.replace('class GeminiBatchTriageAdapter(TriageLlmPort):', 'DEFAULT_GEMINI_MODEL = "gemini-3.8-flash"\nDEFAULT_OLLAMA_MODEL = "gemma4"\n\nclass GeminiBatchTriageAdapter(TriageLlmPort):')

with open('src/adapters/gemini_triage_adapter.py', 'w') as f:
    f.write(text)

# 2. Auto-fix imports and formatting
subprocess.run('.venv/bin/ruff check --fix src lucidia_tool.py', shell=True)
subprocess.run('.venv/bin/ruff format src lucidia_tool.py', shell=True)

# 3. Re-run Quality Gates on source files only
cmds = [
    '.venv/bin/pytest -q',
    '.venv/bin/ruff check src lucidia_tool.py',
    '.venv/bin/ruff format --check src lucidia_tool.py',
    '.venv/bin/mypy src lucidia_tool.py'
]

for cmd in cmds:
    print(f"Running {cmd}...")
    res = subprocess.run(cmd.split(), capture_output=True, text=True)
    if res.returncode != 0:
        print(f"Failed: {cmd}\n{res.stdout}\n{res.stderr}")
        exit(1)

# 4. Push branch
print("Pushing to origin...")
subprocess.run('git config --global user.email "agent@lucidia.local" && git config --global user.name "Lucidia Agent"', shell=True)
res = subprocess.run('git add . && git commit -m "fix: final lint issues" && git push origin feat/model-config-and-ollama', shell=True, capture_output=True, text=True)
print(res.stdout)
if res.returncode != 0:
    print(res.stderr)
