from iotrace.config import Thresholds
from iotrace.rules import (JobRates, bandwidth_hog, evaluate, impact_score, low_avg_io_size,
                           metadata_flood, small_file_storm)

T = Thresholds()
KiB, MiB, GiB = 1024, 1024**2, 1024**3


def job(**kw):
    return JobRates(job_id="1", user="alice", account="physics", **kw)


def test_healthy_checkpoint_raises_nothing():
    j = job(write_Bps=800 * MiB, write_iops=200, md_ops={"open": 2, "close": 2, "stat": 5})
    assert evaluate([j], T) == []


def test_small_file_storm():
    j = job(write_Bps=8 * MiB, write_iops=1000, md_ops={"open": 800, "mknod": 300, "close": 800})
    f = small_file_storm(j, T)
    assert f and f.rule == "small_file_storm" and "1,100 files per second" in f.explanation
    assert "HDF5" in f.suggestion


def test_small_file_storm_needs_small_io():
    j = job(write_Bps=4 * GiB, write_iops=1000, md_ops={"open": 800})   # 4 MiB avg I/O
    assert small_file_storm(j, T) is None


def test_metadata_flood_mentions_stat():
    j = job(md_ops={"stat": 9000, "open": 300})
    f = metadata_flood(j, T)
    assert f and "stat()" in f.explanation and f.severity == "critical"   # 9300 >= 4 x 2000


def test_low_avg_io_size():
    j = job(read_Bps=20 * MiB, read_iops=5000)
    f = low_avg_io_size(j, T)
    assert f and "4.1 KiB" in f.explanation
    assert low_avg_io_size(job(read_Bps=20 * MiB, read_iops=100), T) is None


def test_bandwidth_hog_requires_sustained():
    burst = job(read_Bps=3 * GiB, read_iops=400, sustained_Bps=0.5 * GiB)
    assert bandwidth_hog(burst, T) is None
    hog = job(read_Bps=3 * GiB, read_iops=400, sustained_Bps=2.5 * GiB)
    f = bandwidth_hog(hog, T)
    assert f and f.severity == "warning"


def test_evaluate_orders_critical_first_and_impact():
    a = job(md_ops={"stat": 2500})
    b = JobRates(job_id="2", user="bob", md_ops={"stat": 20000})
    fs = evaluate([a, b], T)
    assert fs[0].job_id == "2" and fs[0].severity == "critical"
    assert impact_score(b, T) > impact_score(a, T)
