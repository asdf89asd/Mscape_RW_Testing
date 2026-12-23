import unittest
from unittest.mock import patch
import json
import app

class Tests(unittest.TestCase):
    def test_incremental_progress_json(self):
        first = json.dumps({'jobs': [{'read': {'io_bytes': 1024}}]})
        second = json.dumps({'jobs': [{'read': {'io_bytes': 2048}}]})
        items, tail = app.decode_fio_updates(first + second[:12])
        self.assertEqual(len(items), 1)
        items, tail = app.decode_fio_updates(tail + second[12:])
        self.assertEqual(items[0]['jobs'][0]['read']['io_bytes'], 2048)
        self.assertEqual(tail, '')

    def test_progress_all_rounds_and_completion_reserve(self):
        self.assertEqual(app.test_progress(0, 0, 100, 2), 0)
        self.assertAlmostEqual(app.test_progress(2, 100, 100, 2), 50)
        self.assertEqual(app.test_progress(5, 100, 100, 2), 99.9)
        self.assertAlmostEqual(app.test_progress(1, 50, 100, 1), 50)

    def test_usb_negotiated_speed_labels(self):
        self.assertIn('USB 2.0',app.usb_speed_label('480'))
        self.assertIn('Gen1',app.usb_speed_label('5000','1'))
        self.assertIn('Gen2',app.usb_speed_label('10000','1'))
        self.assertIn('Gen1×2',app.usb_speed_label('10000','2'))
        self.assertNotIn('Gen2',app.usb_speed_label('10000'))
        self.assertIn('Gen2×2',app.usb_speed_label('20000'))
        self.assertIn('未知',app.usb_speed_label(None))

    def test_vfat_limit(self):
        app.validate_file_size('vfat',3*2**30)
        with self.assertRaises(RuntimeError):app.validate_file_size('vfat',4*2**30)
        app.validate_file_size('exfat',10*2**30)

    def test_uninterruptible_stop_is_bounded(self):
        from unittest.mock import Mock
        import subprocess
        p=Mock();p.poll.return_value=None
        p.wait.side_effect=subprocess.TimeoutExpired('fio',1)
        self.assertFalse(app.stop_process(p))
        self.assertEqual(p.wait.call_count,2)
        self.assertEqual([x.kwargs['timeout'] for x in p.wait.call_args_list],[2,1])
        p.kill.assert_called_once()

    def test_error_guidance(self):
        for raw,code in [('Input/output error','E_IO'),('target is busy','E_BUSY'),('Permission denied','E_PERMISSION'),('No space left','E_SPACE'),('crc mismatch','E_VERIFY')]:
            feedback=app.error_feedback(raw)
            self.assertEqual(feedback['code'],code)
            self.assertEqual(feedback['detail'],raw)
            self.assertTrue(feedback['advice'])

    def test_phases(self):
        w=app.fio_args('/tmp/test',1048576,'write'); r=app.fio_args('/tmp/test',1048576,'read'); v=app.fio_args('/tmp/test',1048576,'verify')
        self.assertIn('--direct=1',w); self.assertIn('--verify=crc32c',w)
        self.assertFalse(any(a.startswith('--verify=') for a in r)); self.assertIn('--rw=read',r)
        self.assertIn('--verify_only=1',v); self.assertIn('--do_verify=1',v)
    def test_system_siblings_protected(self):
        tree={'blockdevices':[{'name':'/dev/a','type':'disk','children':[{'name':'/dev/a1','mountpoints':['/']},{'name':'/dev/a2','mountpoints':[]}]},{'name':'/dev/b','type':'disk','children':[{'name':'/dev/b1','mountpoints':['/media/data']}]}]}
        with patch('app.command',return_value=json.dumps(tree)), patch('app.Path.read_text',return_value='Filename Type Size Used Priority\n'):
            rows=app.inventory()
        self.assertTrue(rows['/dev/a2']['protected']); self.assertFalse(rows['/dev/b1']['protected'])
    def test_format_rejects_system(self):
        with patch('app.os.geteuid',return_value=0,create=True), patch('app.inventory',return_value={'/dev/a1':{'type':'part','protected':True}}), patch('app.command') as cmd:
            with self.assertRaises(RuntimeError): app.format_partition('/dev/a1','ext4','8:1')
            cmd.assert_not_called()
    def test_format_rejects_mounted(self):
        n={'name':'/dev/b1','type':'part','protected':False,'ro':False,'maj:min':'8:1','ancestors':[],'mountpoints':['/media/data']}
        with patch('app.os.geteuid',return_value=0,create=True), patch('app.inventory',return_value={'/dev/b1':n}), patch('app.command') as cmd:
            with self.assertRaises(RuntimeError): app.format_partition('/dev/b1','ext4','8:1')
            cmd.assert_not_called()
    def test_fio_error_is_failure(self):
        with self.assertRaises(RuntimeError): app.summarize({'jobs':[{'error':84}]},'read')

    def test_summarize_extracts_latencies(self):
        raw = {'jobs': [{'error': 0, 'write': {
            'bw_bytes': 104857600, 'iops': 100.0, 'io_bytes': 104857600, 'runtime': 1000,
            'clat_ns': {'min': 1200000, 'mean': 2500000.0, 'max': 8400000, 'percentile': {'99.000000': 5100000}}
        }}]}
        s = app.summarize(raw, 'write')
        self.assertAlmostEqual(s['MiB/s'], 100.0)
        self.assertAlmostEqual(s['mean_latency_ms'], 2.5)
        self.assertAlmostEqual(s['p99_latency_ms'], 5.1)
        self.assertAlmostEqual(s['max_latency_ms'], 8.4)
        self.assertAlmostEqual(s['min_latency_ms'], 1.2)

    def test_ui_settings_persistence_and_clamping(self):
        import tempfile
        from pathlib import Path
        import ui_support
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / 'ui-settings.json'
            self.assertEqual(ui_support.load_ui_settings(cfg_path)['scale'], 100)
            ui_support.save_ui_settings(cfg_path, {'ui_font': 'Noto Sans CJK SC', 'mono_font': 'DejaVu Sans Mono', 'scale': 999, 'kpi_boost': 2, 'density': 'comfortable'})
            loaded = ui_support.load_ui_settings(cfg_path)
            self.assertEqual(loaded['scale'], ui_support.SCALE_MAX)
            self.assertEqual(loaded['ui_font'], 'Noto Sans CJK SC')
            self.assertEqual(loaded['kpi_boost'], 2)
            self.assertEqual(loaded['density'], 'comfortable')
            cfg_path.write_text('{bad json', encoding='utf-8')
            self.assertEqual(ui_support.load_ui_settings(cfg_path)['scale'], 100)

    def test_font_detection_prefers_cjk_and_mono(self):
        import ui_support
        fams = ['Arial', 'DejaVu Sans', 'Noto Sans CJK SC', 'DejaVu Sans Mono', 'Ubuntu Mono']
        detected = ui_support.detect_available_fonts(fams)
        self.assertIn('Noto Sans CJK SC', detected['ui_choices'])
        self.assertIn('Ubuntu Mono', detected['mono_choices'])

    def test_compute_test_plan_and_space_threshold(self):
        import ui_support
        plan_ok = ui_support.compute_test_plan('10', 'GiB', '2', free_bytes=50 * 2**30)
        self.assertTrue(plan_ok['valid'])
        self.assertTrue(plan_ok['space_ok'])
        self.assertEqual(plan_ok['total_write_bytes'], 20 * 2**30)
        self.assertEqual(plan_ok['total_read_bytes'], 40 * 2**30)
        plan_low = ui_support.compute_test_plan('10', 'GiB', '1', free_bytes=5 * 2**30)
        self.assertTrue(plan_low['valid'])
        self.assertFalse(plan_low['space_ok'])
        plan_bad = ui_support.compute_test_plan('abc', 'GiB', '1')
        self.assertFalse(plan_bad['valid'])

    def test_telemetry_tracker_summary(self):
        import ui_support
        t = ui_support.TelemetryTracker()
        t.reset(requested_rounds=2)
        t.record_sample(1, 'write', {'seconds': 1.0, 'interval_seconds': 1.0, 'bytes': 500 * 2**20, 'MiB/s': 500.0})
        t.record_sample(1, 'write', {'seconds': 2.0, 'interval_seconds': 1.0, 'bytes': 900 * 2**20, 'MiB/s': 400.0})
        t.record_result(1, 'write', {'MiB/s': 450.0, 'IOPS': 450.0, 'bytes': 1024 * 2**20, 'seconds': 2.27, 'mean_latency_ms': 2.1, 'p99_latency_ms': 4.5, 'max_latency_ms': 7.2})
        t.record_result(1, 'read', {'MiB/s': 800.0, 'IOPS': 800.0, 'bytes': 1024 * 2**20, 'seconds': 1.28, 'mean_latency_ms': 1.2, 'p99_latency_ms': 2.0, 'max_latency_ms': 3.5})
        t.record_result(1, 'verify', {'MiB/s': 780.0, 'IOPS': 780.0, 'bytes': 1024 * 2**20, 'seconds': 1.31, 'mean_latency_ms': 1.25})
        s = t.summary_fields()
        self.assertIn('500.0/400.0', s['write_peak_low'])
        self.assertIn('450.0/800.0', s['avg_wr'])
        self.assertIn('4.50/2.00', s['lat_p99_wr'])
        self.assertIn('7.20/3.50', s['lat_max_wr'])
        self.assertIn('1/2 轮', t.card_subtext('verify'))

    def test_reporting_html_builds_kpis_and_charts(self):
        from reporting import build_html
        page = build_html({
            'status': 'PASS',
            'requested_rounds': 1,
            'file_bytes': 64 * 2**20,
            'rounds': [{
                'round': 1,
                'integrity': 'PASS',
                'write': {'MiB/s': 335.0, 'IOPS': 335.0, 'bytes': 64 * 2**20, 'seconds': 0.19, 'mean_latency_ms': 2.7, 'p99_latency_ms': 6.1, 'max_latency_ms': 6.2},
                'write_samples': [{'seconds': 0.1, 'interval_seconds': 0.1, 'bytes': 32 * 2**20, 'MiB/s': 320.0}, {'seconds': 0.2, 'interval_seconds': 0.1, 'bytes': 64 * 2**20, 'MiB/s': 350.0}],
            }],
        })
        self.assertIn('<svg', page)
        self.assertIn('区间吞吐量', page)
        self.assertIn('6.200', page)
        self.assertIn('未记录时间序列', build_html({'status': 'FAIL', 'rounds': []}))

    def test_lsblk_compat_mountpoint_fallback_and_types(self):
        legacy_tree = {
            'blockdevices': [
                {
                    'name': '/dev/sda', 'type': 'disk', 'size': '512000', 'ro': '0',
                    'mountpoint': None, 'children': [
                        {'name': '/dev/sda1', 'type': 'part', 'size': None, 'ro': '0', 'mountpoint': '/media/data'},
                        {'name': '/dev/sda2', 'type': 'part', 'size': '1024', 'ro': '1', 'mountpoint': None},
                    ],
                }
            ]
        }
        calls = []
        def fake_cmd(args):
            calls.append(args)
            if 'MOUNTPOINTS' in args[-1]:
                raise RuntimeError('lsblk: unknown column: MOUNTPOINTS')
            return json.dumps(legacy_tree)
        with patch('app.command', side_effect=fake_cmd), patch('app.Path.read_text', return_value='Filename Type Size Used Priority\n'):
            rows = app.inventory()
        self.assertEqual(len(calls), 2)
        self.assertEqual(rows['/dev/sda']['size'], 512000)
        self.assertFalse(rows['/dev/sda']['ro'])
        self.assertEqual(rows['/dev/sda1']['size'], 0)
        self.assertEqual(rows['/dev/sda1']['mountpoints'], ['/media/data'])
        self.assertTrue(rows['/dev/sda2']['ro'])
        self.assertEqual(rows['/dev/sda2']['mountpoints'], [])

    def test_decode_fio_skips_leading_non_json_notes(self):
        payload = json.dumps({'jobs': [{'write': {'io_bytes': 4096}}]})
        items, tail = app.decode_fio_updates('Note: fio 3.28 notice line\n' + payload)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]['jobs'][0]['write']['io_bytes'], 4096)
        self.assertEqual(tail, '')

    def test_summarize_bw_fallback_and_null_percentile(self):
        raw = {'jobs': [{'error': 0, 'read': {'bw': 2048, 'iops': 2.0, 'io_bytes': 2097152, 'runtime': 1000, 'clat_ns': {'mean': 1000000, 'percentile': None}}}]}
        s = app.summarize(raw, 'read')
        self.assertAlmostEqual(s['MiB/s'], 2.0)
        self.assertIsNone(s['p99_latency_ms'])

    def test_format_partition_accepts_sudo_uid(self):
        import os
        from unittest.mock import Mock
        n = {'name': '/dev/b1', 'type': 'part', 'protected': False, 'ro': False, 'maj:min': '8:1', 'ancestors': [], 'mountpoints': []}
        fake_pwd = Mock()
        fake_pwd.getpwuid.return_value = Mock(pw_gid=1000)
        with patch('app.os.geteuid', return_value=0, create=True), \
                patch.dict(os.environ, {'SUDO_UID': '1000'}, clear=True), \
                patch.dict('sys.modules', {'pwd': fake_pwd}), \
                patch('app.inventory', return_value={'/dev/b1': n}), \
                patch('app.command', return_value='ok') as cmd:
            app.format_partition('/dev/b1', 'ext4', '8:1')
            cmd.assert_called_once()
            self.assertIn('root_owner=1000:1000', cmd.call_args[0][0])

    def test_exfat_mkfs_flag_compat(self):
        from unittest.mock import Mock
        with patch('app.subprocess.run', return_value=Mock(stdout='Usage: mkfs.exfat -n label', stderr='')):
            self.assertEqual(app._exfat_mkfs_args('/dev/sdb1'), ['mkfs.exfat', '-n', 'THOR_TEST', '/dev/sdb1'])
        with patch('app.subprocess.run', return_value=Mock(stdout='Usage: mkfs.exfat -L label', stderr='')):
            self.assertEqual(app._exfat_mkfs_args('/dev/sdb1'), ['mkfs.exfat', '-L', 'THOR_TEST', '/dev/sdb1'])

    def test_python310_ast_compatibility(self):
        import ast
        from pathlib import Path
        root = Path(__file__).resolve().parent
        for fname in ('app.py', 'bench_guide.py', 'bench_profiles.py', 'ui_support.py', 'reporting.py', 'storage_engine.py', 'emmc_nvme_5stage_bench.py', 'build_deb.py'):
            src = (root / fname).read_text(encoding='utf-8')
            ast.parse(src, filename=fname, feature_version=(3, 10))
            ast.parse(src, filename=fname, feature_version=(3, 8))

    def test_authoritative_profiles_and_engine_fallback(self):
        import bench_profiles as bp
        self.assertEqual(bp.resolve_ioengine('auto', 1, {'psync', 'io_uring'}), 'psync')
        self.assertEqual(bp.resolve_ioengine('auto', 8, {'psync', 'libaio', 'io_uring'}), 'io_uring')
        self.assertEqual(bp.resolve_ioengine('auto', 8, {'psync', 'libaio'}), 'libaio')
        self.assertEqual(bp.resolve_ioengine('io_uring', 8, {'psync'}), 'psync')
        cdm = bp.build_stage_plan('cdm_suite', available_engines={'psync', 'io_uring'})
        self.assertEqual(len(cdm), 9)
        self.assertEqual(cdm[0]['ioengine'], 'io_uring')
        self.assertTrue(cdm[-1]['time_based'])
        self.assertEqual(cdm[-1]['bs'], '4K')
        rnd = bp.build_stage_plan('rnd4k_mix', available_engines={'psync', 'libaio'})
        self.assertTrue(any(s['mode'] == 'randrw' and s['rwmixread'] == 70 for s in rnd))
        custom_multi = bp.build_stage_plan('custom', custom_opts={'pattern': 'seq', 'bs': '128K', 'iodepth': 8, 'numjobs': 2, 'do_verify': True}, available_engines={'psync', 'libaio'})
        self.assertFalse(any(s['mode'] == 'verify' for s in custom_multi))

    def test_fio_args_random_mixed_and_async(self):
        a_rand = app.fio_args('/tmp/t', 64 * 2**20, 'randrw', bs='4K', iodepth=16, ioengine='io_uring', verify_write=False, time_based=True, runtime=15, rwmixread=70)
        self.assertIn('--direct=1', a_rand)
        self.assertIn('--bs=4K', a_rand)
        self.assertIn('--iodepth=16', a_rand)
        self.assertIn('--ioengine=io_uring', a_rand)
        self.assertIn('--rwmixread=70', a_rand)
        self.assertIn('--time_based=1', a_rand)
        self.assertIn('--runtime=15', a_rand)
        self.assertIn('--randrepeat=0', a_rand)
        self.assertIn('--norandommap=1', a_rand)
        self.assertFalse(any(x.startswith('--verify=') for x in a_rand))

    def test_summarize_mixed_randrw_and_decimal_mb(self):
        raw = {'jobs': [{'error': 0,
            'read': {'bw_bytes': 70 * 1048576, 'iops': 17920.0, 'io_bytes': 700 * 1048576, 'runtime': 10000, 'clat_ns': {'mean': 500000, 'max': 4000000, 'min': 100000, 'percentile': {'95.000000': 900000, '99.000000': 1500000, '99.900000': 3000000}}},
            'write': {'bw_bytes': 30 * 1048576, 'iops': 7680.0, 'io_bytes': 300 * 1048576, 'runtime': 10000, 'clat_ns': {'mean': 800000, 'max': 6000000, 'min': 150000, 'percentile': {'95.000000': 1200000, '99.000000': 2500000, '99.900000': 4500000}}},
        }]}
        s = app.summarize(raw, 'mixed')
        self.assertAlmostEqual(s['MiB/s'], 100.0)
        self.assertAlmostEqual(s['MB/s'], 104.8576)
        self.assertAlmostEqual(s['IOPS'], 25600.0)
        self.assertAlmostEqual(s['p99_latency_ms'], 2.5)
        self.assertAlmostEqual(s['p999_latency_ms'], 4.5)
        self.assertAlmostEqual(s['max_latency_ms'], 6.0)

    def test_stability_analysis_cv_and_dropoff(self):
        import bench_profiles as bp
        stable = bp.analyze_samples([{'MiB/s': 500}, {'MiB/s': 505}, {'MiB/s': 498}, {'MiB/s': 502}, {'MiB/s': 501}, {'MiB/s': 499}])
        self.assertEqual(stable['verdict'], '极稳')
        self.assertLess(stable['cv_pct'], 5.0)
        dropoff = bp.analyze_samples([{'MiB/s': 800}, {'MiB/s': 790}, {'MiB/s': 780}, {'MiB/s': 300}, {'MiB/s': 280}, {'MiB/s': 270}])
        self.assertIn('明显掉速', dropoff['verdict'])
        self.assertGreater(dropoff['dropoff_pct'], 50.0)

    def test_reporting_multistage_cdm_html(self):
        from reporting import build_html
        page = build_html({
            'status': 'PASS',
            'profile_name': 'CrystalDiskMark 综合基准',
            'profile_authority': 'CrystalDiskMark 8 标准四项 + CRC32C 校验',
            'requested_rounds': 1,
            'file_bytes': 1024 * 2**20,
            'device': {'name': '/dev/sda1', 'media_type': 'SSD / 闪存', 'io_scheduler': 'none', 'block_size_label': '512/4096 B', 'temperature_c': 41.0},
            'rounds': [{
                'round': 1,
                'integrity': 'PASS',
                'stage_order': [
                    {'key': 'seq_q8_write', 'label': 'SEQ1M Q8T1 顺序写', 'kpi_bucket': 'write', 'bs': '1M', 'iodepth': 8, 'numjobs': 1, 'ioengine': 'io_uring', 'is_random': False},
                    {'key': 'rnd4k_q32_read', 'label': 'RND4K Q32T1 随机读', 'kpi_bucket': 'read', 'bs': '4K', 'iodepth': 32, 'numjobs': 1, 'ioengine': 'io_uring', 'is_random': True},
                ],
                'seq_q8_write': {'MiB/s': 900.0, 'MB/s': 943.7, 'IOPS': 900.0, 'bytes': 1024 * 2**20, 'seconds': 1.13, 'mean_latency_ms': 8.8, 'p99_latency_ms': 12.1, 'max_latency_ms': 18.0},
                'rnd4k_q32_read': {'MiB/s': 250.0, 'MB/s': 262.1, 'IOPS': 64000.0, 'bytes': 3750 * 2**20, 'seconds': 15.0, 'mean_latency_ms': 0.5, 'p99_latency_ms': 1.2, 'max_latency_ms': 3.4},
            }],
        })
        self.assertIn('CrystalDiskMark 综合基准', page)
        self.assertIn('RND4K Q32T1 随机读', page)
        self.assertIn('64000', page)
        self.assertIn('41.0°C', page)

    def test_prepare_and_cleanup_allow_whole_disk_ext4(self):
        import os, tempfile
        from pathlib import Path
        from unittest.mock import Mock
        with tempfile.TemporaryDirectory() as mnt:
            mnt_path = str(Path(mnt).resolve())
            disk = {'name': '/dev/nvme0n1', 'type': 'disk', 'protected': False, 'ro': False, 'maj:min': '259:0', 'fstype': 'ext4', 'mountpoints': [mnt_path]}
            fake_pwd = Mock()
            fake_pwd.getpwuid.return_value = Mock(pw_gid=1000)
            with patch('app.os.geteuid', return_value=0, create=True), \
                    patch('app.os.chown', create=True), \
                    patch.dict(os.environ, {'SUDO_UID': '1000'}, clear=True), \
                    patch.dict('sys.modules', {'pwd': fake_pwd}), \
                    patch('app.Path.is_mount', return_value=True), \
                    patch('app.inventory', return_value={'/dev/nvme0n1': disk}):
                app.prepare_test_directory('/dev/nvme0n1', '259:0', mnt_path)
            created = [p for p in Path(mnt_path).iterdir() if p.name.startswith('.thor-bench-')]
            self.assertEqual(len(created), 1)
            created[0].rmdir()

    def test_emmc_aux_filter_space_guard_and_five_stage_diagnostics(self):
        import bench_profiles as bp
        import storage_engine as se
        from reporting import build_html

        self.assertTrue(se.is_auxiliary_block_device('/dev/mmcblk0boot0'))
        self.assertTrue(se.is_auxiliary_block_device('/dev/mmcblk0rpmb'))
        self.assertTrue(se.is_auxiliary_block_device('/dev/ram0'))
        self.assertFalse(se.is_auxiliary_block_device('/dev/mmcblk0p1'))
        self.assertFalse(se.is_auxiliary_block_device('/dev/nvme0n1p1'))

        # 系统盘双重空间安全阀：预留 >= 2 GiB 且 <= 50% 可用空间
        ok1, _, _ = se.check_system_disk_space_guard(10 * 2**30, 4 * 2**30, is_system_disk=True)
        self.assertTrue(ok1)
        ok2, _, _ = se.check_system_disk_space_guard(10 * 2**30, 6 * 2**30, is_system_disk=True)
        self.assertFalse(ok2)
        ok3, _, _ = se.check_system_disk_space_guard(3 * 2**30, 1536 * 2**20, is_system_disk=True)
        self.assertFalse(ok3)

        stages = bp.build_stage_plan('five_stage', available_engines={'native-odirect'})
        self.assertEqual(len(stages), 6)
        self.assertEqual([s['key'] for s in stages], ['write', 'read', 'verify', 'rnd4k_write', 'rnd4k_read', 'rnd4k_mix70'])

        fake_entry = {
            'round': 1,
            'integrity': 'PASS',
            'stage_order': stages,
            'write': {'MiB/s': 180.5, 'MB/s': 189.3, 'IOPS': 180.5, 'bytes': 512 * 2**20, 'seconds': 2.83, 'mean_latency_ms': 5.1, 'p50_latency_ms': 5.05, 'p99_latency_ms': 15.6, 'max_latency_ms': 22.0, 'disk_util_pct': 96.4},
            'write_stability': {'cv_pct': 1.4, 'verdict': '极稳', 'count': 4},
            'read': {'MiB/s': 263.7, 'MB/s': 276.5, 'IOPS': 263.7, 'bytes': 512 * 2**20, 'seconds': 1.94, 'mean_latency_ms': 3.7, 'p50_latency_ms': 3.74, 'p99_latency_ms': 4.1, 'max_latency_ms': 5.2, 'disk_util_pct': 97.0},
            'verify': {'MiB/s': 162.0, 'MB/s': 169.9, 'IOPS': 162.0, 'bytes': 512 * 2**20, 'seconds': 3.16, 'mean_latency_ms': 6.0, 'p50_latency_ms': 6.0, 'p99_latency_ms': 7.1, 'max_latency_ms': 9.0, 'disk_util_pct': 62.4},
            'rnd4k_write': {'MiB/s': 45.8, 'MB/s': 48.0, 'IOPS': 11729.0, 'bytes': 275 * 2**20, 'seconds': 6.0, 'mean_latency_ms': 0.08, 'p50_latency_ms': 0.073, 'p99_latency_ms': 0.099, 'max_latency_ms': 39.8, 'disk_util_pct': 82.6},
            'rnd4k_read': {'MiB/s': 23.3, 'MB/s': 24.4, 'IOPS': 5954.0, 'bytes': 140 * 2**20, 'seconds': 6.0, 'mean_latency_ms': 0.16, 'p50_latency_ms': 0.153, 'p99_latency_ms': 0.214, 'max_latency_ms': 0.54, 'disk_util_pct': 83.3},
            'rnd4k_mix70': {'MiB/s': 20.3, 'MB/s': 21.3, 'IOPS': 5193.0, 'read_IOPS': 3598.0, 'write_IOPS': 1595.0, 'bytes': 121 * 2**20, 'seconds': 6.0, 'mean_latency_ms': 0.19, 'p50_latency_ms': 0.197, 'p99_latency_ms': 1.06, 'read_p99_latency_ms': 1.06, 'write_p99_latency_ms': 0.12, 'max_latency_ms': 2.5, 'disk_util_pct': 84.9},
        }
        diags = se.evaluate_five_stage_diagnostics(fake_entry)
        self.assertEqual(len(diags), 5)
        self.assertTrue(all(d['status'] == '正常' for d in diags))

        html_out = build_html({'status': 'PASS', 'profile_name': 'NVMe / eMMC 五项综合评估', 'requested_rounds': 1, 'file_bytes': 512 * 2**20, 'device': {'name': '/dev/mmcblk0p1', 'emmc_life_label': 'TLC:0%~10%', 'emmc_pre_eol': '正常'}, 'rounds': [fake_entry]})
        self.assertIn('五项核心性能验收诊断', html_out)
        self.assertIn('读 3598 / 写 1595', html_out)
        self.assertIn('96.4%', html_out)
        self.assertIn('153 μs', html_out)
        self.assertIn('核心参数作用与标准测试解读', html_out)
        self.assertIn('eMMC 5.1 基线', html_out)

    def test_media_tier_options_and_guide_glossary(self):
        import bench_guide as bg
        import bench_profiles as bp
        import storage_engine as se

        self.assertEqual(bg.resolve_effective_tier('auto', {'name': '/dev/mmcblk0p1'}), 'emmc')
        self.assertEqual(bg.resolve_effective_tier('auto', {'name': '/dev/nvme0n1p1'}), 'nvme')
        self.assertEqual(bg.resolve_effective_tier('nvme', {'name': '/dev/mmcblk0p1'}), 'nvme')

        emmc_plan = bp.build_stage_plan('five_stage', available_engines={'psync', 'io_uring'}, media_tier='emmc')
        nvme_plan = bp.build_stage_plan('five_stage', available_engines={'psync', 'io_uring'}, media_tier='nvme')
        self.assertEqual(emmc_plan[0]['iodepth'], 2)
        self.assertEqual(emmc_plan[3]['iodepth'], 4)
        self.assertEqual(nvme_plan[0]['iodepth'], 8)
        self.assertEqual(nvme_plan[3]['iodepth'], 32)

        # 同一份 180 MB/s 顺序写在 eMMC 档应判为“正常”，强制按 NVMe 档 (>=400 MB/s) 则应判为“关注”
        sample_round = {'write': {'MiB/s': 180.0, 'MB/s': 188.7, 'disk_util_pct': 96.0}, 'write_stability': {'cv_pct': 1.5, 'verdict': '极稳'}}
        d_emmc = se.evaluate_five_stage_diagnostics(sample_round, media_tier='emmc')
        d_nvme = se.evaluate_five_stage_diagnostics(sample_round, media_tier='nvme')
        self.assertEqual(d_emmc[0]['status'], '正常')
        self.assertEqual(d_nvme[0]['status'], '关注')

        guide_txt = bg.format_cli_guide_text()
        self.assertIn('O_DIRECT', guide_txt)
        self.assertIn('7:3', guide_txt)
        self.assertIn('HS400', guide_txt)

    def test_root_mode_helpers_and_pure_root_format(self):
        import os
        from unittest.mock import Mock
        with patch('app._is_root', return_value=True), \
                patch('app.subprocess.run', return_value=Mock(returncode=0, stdout='direct-ok', stderr='')) as srun:
            out = app.authorized_command(['echo', 'hi'])
            self.assertEqual(out, 'direct-ok')
            self.assertEqual(srun.call_args[0][0], ['echo', 'hi'])

        n = {'name': '/dev/b1', 'type': 'part', 'protected': False, 'ro': False, 'maj:min': '8:1', 'ancestors': [], 'mountpoints': []}
        with patch('app.os.geteuid', return_value=0, create=True), \
                patch.dict(os.environ, {}, clear=True), \
                patch('app.inventory', return_value={'/dev/b1': n}), \
                patch('app.command', return_value='ok') as cmd:
            app.format_partition('/dev/b1', 'ext4', '8:1')
            cmd.assert_called_once()
            self.assertEqual(cmd.call_args[0][0], ['mkfs.ext4', '-L', 'THOR_TEST', '/dev/b1'])

    def test_deb_contains_polkit_and_root_launcher(self):
        import io
        import tarfile
        from pathlib import Path
        import build_deb

        build_deb.main()
        deb_path = Path(build_deb.OUT) / f"thor-disk-bench_{build_deb.VERSION}_all.deb"
        self.assertTrue(deb_path.exists())
        raw = deb_path.read_bytes()
        self.assertTrue(raw.startswith(b'!<arch>\n'))

        pos = 8
        members = {}
        while pos + 60 <= len(raw):
            header = raw[pos:pos + 60].decode('ascii')
            name = header[:16].strip()
            size = int(header[48:58].strip())
            data = raw[pos + 60:pos + 60 + size]
            members[name] = data
            pos += 60 + size + (size % 2)

        self.assertIn('data.tar.gz', members)
        with tarfile.open(fileobj=io.BytesIO(members['data.tar.gz']), mode='r:gz') as tf:
            names = set(tf.getnames())
            self.assertIn('usr/share/polkit-1/actions/com.thor.diskbench.policy', names)
            self.assertIn('opt/thor-disk-bench/launch_root.sh', names)
            self.assertIn('usr/bin/thor-disk-bench', names)
            self.assertIn('usr/bin/thor-disk-bench-cli', names)
            self.assertIn('etc/systemd/system/thor-disk-bench.service', names)
            self.assertIn('etc/mscape-tools.d/thor-disk-bench.json', names)
            self.assertIn('opt/thor-disk-bench/server.py', names)
            self.assertIn('opt/thor-disk-bench/web/index.html', names)
            for script_name in ('opt/thor-disk-bench/launch_root.sh', 'usr/bin/thor-disk-bench', 'usr/bin/thor-disk-bench-cli'):
                script_bytes = tf.extractfile(script_name).read()
                self.assertNotIn(b'\r\n', script_bytes, f'{script_name} 不应包含 CRLF')

if __name__=='__main__': unittest.main()
