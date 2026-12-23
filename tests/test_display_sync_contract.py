"""编译协议描述符，锁定连接和可见点读取的兼容性及最小增量报文。"""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from google.protobuf import descriptor_pb2, descriptor_pool, message_factory


ROOT = Path(__file__).resolve().parents[1]
PROTOCOLS = ("ModbusRTU", "ModbusTCP", "DLT645", "IEC104")


class DisplaySyncContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as temporary:
            descriptor = Path(temporary) / "display.pb"
            subprocess.run([shutil.which("protoc") or "protoc", "--proto_path=.",
                            f"--descriptor_set_out={descriptor}", "--include_imports",
                            *(name + ".proto" for name in (*PROTOCOLS, "DataCenter"))],
                           cwd=ROOT, check=True, capture_output=True)
            files = descriptor_pb2.FileDescriptorSet.FromString(descriptor.read_bytes()).file
        cls.pool = descriptor_pool.DescriptorPool()
        for file in files:
            cls.pool.Add(file)

    def message(self, protocol, name):
        return message_factory.GetMessageClass(
            self.pool.FindMessageTypeByName(f"{protocol}Proto.{name}"))

    def service(self, protocol):
        return self.pool.FindServiceByName(f"{protocol}Proto.{protocol}Service")

    # 连接增量接口追加到既有一元或流式接口之后，不改动原始列表的线格式。
    def test_link_list_compatibility(self):
        for protocol in PROTOCOLS:
            with self.subTest(protocol=protocol):
                service = self.service(protocol)
                self.assertEqual(service.methods_by_name["ListLinks"].input_type.name, "Empty")
                self.assertEqual(service.methods[-1].name, "ListLinkChanges")
                self.assertFalse(service.methods[-1].server_streaming)
                self.assertEqual(service.methods[-1].input_type.name, "ListLinkChangesRequest")
                self.assertEqual(service.methods[-1].output_type.name, "ListLinkChangesResponse")
                self.assertEqual(self.message(protocol, "ListLinksResponse")(
                    links=[self.message(protocol, "LinkInfo")(conn_id=7)]).SerializeToString(),
                    bytes.fromhex("0a021007"))

    # 状态清零时只带编号，缺省配置与完整配置必须可区分，删除编号单独传输。
    def test_link_status_only_and_removal(self):
        for protocol in PROTOCOLS:
            with self.subTest(protocol=protocol):
                response = self.message(protocol, "ListLinkChangesResponse").FromString(
                    bytes.fromhex("0a01611a021007220109"))
                self.assertEqual(response.cursor, "a")
                self.assertFalse(response.full)
                self.assertFalse(response.links[0].HasField("config"))
                self.assertEqual(response.links[0].conn_id, 7)
                self.assertEqual(list(response.removed_conn_ids), [9])

    # 仅 RTU 恢复期间传进度，数量未知的空消息和恢复完成时缺少消息可以区分。
    def test_rtu_restore_progress_is_independent_of_link_rows(self):
        for kind, prefix in (("ListLinksResponse", "12"), ("ListLinkChangesResponse", "2a")):
            with self.subTest(kind=kind):
                response = self.message("ModbusRTU", kind)
                self.assertFalse(response.FromString(b"").HasField("restore_progress"))
                pending = response.FromString(bytes.fromhex(prefix + "00"))
                self.assertTrue(pending.HasField("restore_progress"))
                self.assertEqual(pending.restore_progress.total, 0)
                restoring = response.FromString(bytes.fromhex(prefix + "050865108601"))
                self.assertEqual(restoring.restore_progress.processed, 101)
                self.assertEqual(restoring.restore_progress.total, 134)
                self.assertEqual(len(restoring.links), 0)

    # 后续请求省略标签，源端和目的端共享零基序号；时间增量不得误判为删除。
    def test_visible_point_delta(self):
        service = self.service("DataCenter")
        self.assertEqual(service.methods[-1].name, "ReadVisiblePoints")
        self.assertFalse(service.methods[-1].server_streaming)
        request = self.message("DataCenter", "ReadVisiblePointsRequest")(
            conn_id=7, destination=True, cursor="b")
        self.assertEqual(request.SerializeToString(), bytes.fromhex("08071801220162"))
        response = self.message("DataCenter", "ReadVisiblePointsResponse").FromString(
            bytes.fromhex("0a0163120230011a040801107b"))
        self.assertEqual(response.cursor, "c")
        self.assertEqual(response.changes[0].index, 0)
        self.assertTrue(response.changes[0].removed)
        self.assertEqual((response.times[0].index, response.times[0].ts_ms), (1, 123))
        self.assertFalse(response.reset_required)
