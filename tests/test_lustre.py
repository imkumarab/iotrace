from iotrace.collector.lustre import parse_job_stats, slurm_job_id

OST = """obdfilter.scratch-OST0000.job_stats=
job_stats:
- job_id:          4211873
  snapshot_time:   1730368000.123456789 secs.nsecs
  read_bytes:      { samples:          12, unit: bytes, min:    4096, max: 1048576, sum:         8392704 }
  write_bytes:     { samples:           3, unit: bytes, min:    4096, max: 1048576, sum:         2101248 }
  getattr:         { samples:           5, unit:  usecs, min:      10, max:      40, sum:             100 }
  punch:           { samples:           1, unit:  usecs, min:      10, max:      10, sum:              10 }
- job_id:          cp.1000
  snapshot_time:   1730368000.123456789 secs.nsecs
  read_bytes:      { samples:           1, unit: bytes, min:    4096, max:    4096, sum:            4096 }
  write_bytes:     { samples:           0, unit: bytes, min:       0, max:       0, sum:               0 }
obdfilter.scratch-OST0001.job_stats=
job_stats:
- job_id:          4211873
  snapshot_time:   1730368000.123456789 secs.nsecs
  read_bytes:      { samples:           8, unit: bytes, min:    4096, max: 1048576, sum:         1000000 }
  write_bytes:     { samples:           0, unit: bytes, min:       0, max:       0, sum:               0 }
"""

# Older Lustre (2.10-era) prints metadata ops as reqs without min/max/sum.
MDT_OLD = """mdt.scratch-MDT0000.job_stats=
job_stats:
- job_id:          4211873
  snapshot_time:   1730368000
  open:            { samples:         100, unit:  reqs }
  close:           { samples:          99, unit:  reqs }
  getattr:         { samples:        1500, unit:  reqs }
  mkdir:           { samples:           2, unit:  reqs }
  samedir_rename:  { samples:           1, unit:  reqs }
"""


def test_sums_across_targets_and_types():
    jobs = parse_job_stats(OST + MDT_OLD)
    j = jobs["4211873"]
    assert j.read_ops == 20 and j.read_bytes == 8392704 + 1000000
    assert j.write_ops == 3 and j.write_bytes == 2101248
    assert j.md_ops["stat"] == 1505          # MDT getattr + OST getattr
    assert j.md_ops["open"] == 100 and j.md_ops["close"] == 99
    assert j.md_ops["rename"] == 1 and j.md_ops["mkdir"] == 2
    assert "punch" not in j.md_ops


def test_non_slurm_job_kept():
    jobs = parse_job_stats(OST)
    assert jobs["cp.1000"].read_bytes == 4096


def test_empty_input():
    assert parse_job_stats("") == {}
    assert parse_job_stats("mdt.x-MDT0000.job_stats=\njob_stats:\n") == {}


def test_slurm_job_id():
    assert slurm_job_id("4211873") == "4211873"
    assert slurm_job_id("4211873.alice") == "4211873"
    assert slurm_job_id("4211873_7") == "4211873"
    assert slurm_job_id("cp.1000") is None
    assert slurm_job_id("") is None
