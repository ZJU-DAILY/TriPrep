# RADP Benchmark Directory

The **RADP** (**R**equirement-**A**ware **D**ata **P**reparation) benchmark is hosted externally due to the size of its source tables (~15.3 GiB / ~16.4 GB across 508 real-world data preparation tasks).

## Download

- **RADP Benchmark Archive (`RADP.tar.gz`, 3.33 GiB)**: <https://drive.google.com/file/d/1EiQ_ELLB7yFJwJPYFlYh4_AFZnlkwl8p>
- **SHA-256**: `90df59d74a22080c074d9d51491493c6910c534ad1751a21e84932078517c1d3`

For headless Linux servers, you can download the archive with [`gdown`](https://github.com/wkentaro/gdown) and verify its checksum:

```bash
pip install gdown
gdown 1EiQ_ELLB7yFJwJPYFlYh4_AFZnlkwl8p -O RADP.tar.gz
echo "90df59d74a22080c074d9d51491493c6910c534ad1751a21e84932078517c1d3  RADP.tar.gz" | sha256sum -c -
```

## Expected Directory Layout

Download `RADP.tar.gz` (which contains `cases/<case_id>/`) and extract it into `src/` from the repository root:

```bash
# From inside the TriPrep repository root:
tar -xzf /path/to/RADP.tar.gz -C src
```

Expected layout after extraction:

```text
src/cases/
├── 0001/ ... 0255/          # RADP-P (255 cases, from PrepBench)
├── 1001/ ... 1091/          # RADP-E (89 cases, from ELT-Bench; IDs 1050 and 1087 omitted)
└── 2001/ ... 2164/          # RADP-A (164 cases, from Auto-Pipeline)
```

Each case directory `<case_id>/` contains:

```text
<case_id>/
├── task.json                # Task ID, source table declarations, and target schemas
├── user_instruction.md      # Initial natural-language instruction (may omit details)
├── user_profile.md          # Hidden user profile (Background, Knowledge, Requirements) for the user simulator
├── checklist.py             # Executable requirement-level evaluation checklist
└── *.csv                    # Source CSV table(s)
```

Once extracted, `src/experiment.py` automatically discovers all cases under `src/cases/`.

## License Note

While the TriPrep codebase is licensed under MIT, RADP-authored benchmark artifacts are distributed under CC BY-SA 4.0 and retained source tables remain subject to their respective upstream benchmark licenses (PrepBench, ELT-Bench, and Auto-Pipeline).
