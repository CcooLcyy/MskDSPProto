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
                            *(name + ".proto" for name in (*PROTOCOLS, "DataCenter", "AGC", "AVC",
                                                           "Calc", "ControlOrchestrator"))],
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

    # 请求通过元数据选择精简视图，老设备忽略请求时不能把缺省值当成零。
    def test_counts_distinguish_an_empty_summary_from_a_legacy_reply(self):
        for protocol in ("AGC", "AVC"):
            with self.subTest(protocol=protocol):
                service = self.service(protocol)
                self.assertEqual(service.methods_by_name["ListGroups"].input_type.name, "Empty")
                self.assertEqual(service.methods_by_name["GetGroup"].output_type.name, "GroupInfo")
                info = self.message(protocol, "GroupInfo")()
                self.assertFalse(info.HasField("summary_member_count"))
                info.summary_member_count = 0
                decoded = type(info).FromString(info.SerializeToString())
                self.assertTrue(decoded.HasField("summary_member_count"))
        for protocol in PROTOCOLS:
            with self.subTest(protocol=protocol):
                links = self.message(protocol, "ListLinksResponse")()
                self.assertFalse(links.HasField("total_links"))
                links.total_links = 0
                decoded = type(links).FromString(links.SerializeToString())
                self.assertTrue(decoded.HasField("total_links"))
                self.assertFalse(decoded.links)

    # 就地策略轮询可读指定 AVC 组的实时摘要，常规详情请求仍只发组名。
    def test_avc_group_summary_is_opt_in(self):
        request = self.message("AVC", "GetGroupRequest")(group_name="A")
        self.assertEqual(request.SerializeToString(), bytes.fromhex("0a0141"))
        self.assertFalse(request.HasField("summary_only"))
        request.summary_only = True
        self.assertTrue(type(request).FromString(request.SerializeToString()).summary_only)

    # 原有连接名请求仍是整表，空结果的新旧设备通过 page 的消息存在性区分。
    def test_point_table_page_keeps_the_old_unary_request(self):
        for protocol in PROTOCOLS:
            with self.subTest(protocol=protocol):
                rpc = self.service(protocol).methods_by_name["GetPointTable"]
                self.assertFalse(rpc.client_streaming or rpc.server_streaming)
                request = self.message(protocol, "GetPointTableRequest")(conn_name="A")
                self.assertEqual(request.SerializeToString(), bytes.fromhex("0a0141"))
                self.assertFalse(request.HasField("page"))
                request.page.offset = 50000
                request.page.limit = 100
                self.assertTrue(request.HasField("page"))
                self.assertFalse(request.page.HasField("selection"))
                request.page.selection.SetInParent()
                self.assertTrue(type(request).FromString(request.SerializeToString()).page.HasField("selection"))
                table = self.message(protocol, "PointTable").FromString(bytes.fromhex("0a0141"))
                self.assertFalse(table.HasField("page"))
                table.page.revision = "9007199254740993"
                table.page.offset = request.page.offset
                decoded = type(table).FromString(table.SerializeToString())
                self.assertTrue(decoded.HasField("page"))
                self.assertEqual(decoded.page.revision, "9007199254740993")
                self.assertEqual((decoded.page.total, decoded.page.offset), (0, 50000))
                self.assertFalse(self.message(protocol, "UpsertPointTableRequest")().HasField(
                    "expected_revision"))

    # 未分类筛选、只读模拟总数以及快照为零都必须保留存在性。
    def test_iec104_zero_filters_and_empty_selection_are_explicit(self):
        request = self.message("IEC104", "GetPointTableRequest")()
        self.assertFalse(request.page.HasField("ioa_category"))
        request.page.ioa_category = 0
        self.assertTrue(request.page.HasField("ioa_category"))
        snapshot = self.message("IEC104", "SimulationRequest")(conn_name="A")
        self.assertFalse(snapshot.HasField("selection"))
        snapshot.selection.SetInParent()
        self.assertTrue(type(snapshot).FromString(snapshot.SerializeToString()).HasField("selection"))
        response = self.message("IEC104", "SimulationSnapshot")()
        self.assertFalse(response.HasField("total"))
        response.total = 0
        self.assertTrue(type(response).FromString(response.SerializeToString()).HasField("total"))
        event = self.message("IEC104", "SoeEvent")()
        self.assertFalse(event.HasField("point_tag"))
        event.point_tag = ""
        self.assertTrue(type(event).FromString(event.SerializeToString()).HasField("point_tag"))

    # 连接增量接口追加到既有一元或流式接口之后，不改动原始列表的线格式。
    def test_link_list_compatibility(self):
        for protocol in PROTOCOLS:
            with self.subTest(protocol=protocol):
                service = self.service(protocol)
                self.assertEqual(service.methods_by_name["ListLinks"].input_type.name, "Empty")
                # IEC104 仅在增量接口之后追加在线切换接口，保留原有位置。
                changes = service.methods[-2 if protocol == "IEC104" else -1]
                self.assertEqual(changes.name, "ListLinkChanges")
                self.assertFalse(changes.client_streaming or changes.server_streaming)
                self.assertEqual(changes.input_type.name, "ListLinkChangesRequest")
                self.assertEqual(changes.output_type.name, "ListLinkChangesResponse")
                self.assertEqual(self.message(protocol, "ListLinksResponse")(
                    links=[self.message(protocol, "LinkInfo")(conn_id=7)]).SerializeToString(),
                    bytes.fromhex("0a021007"))

    # 在线切换是独立的一元操作。显式切回标准不能和未选择模式混淆。
    def test_iec104_online_switch_preserves_explicit_standard_and_old_capability(self):
        rpc = self.service("IEC104").methods[-1]
        self.assertEqual(rpc.name, "SetCommunicationMode")
        self.assertFalse(rpc.client_streaming or rpc.server_streaming)
        self.assertEqual(rpc.input_type.name, "SetCommunicationModeRequest")
        self.assertEqual(rpc.output_type.name, "LinkInfo")
        request = self.message("IEC104", rpc.input_type.name)(conn_name="A", conn_id=7)
        for field in ("mode", "expected_configured_mode"):
            self.assertFalse(request.HasField(field))
            setattr(request, field, 0)
        self.assertEqual(request.SerializeToString(), bytes.fromhex("0a0141100718002000"))
        response = self.message("IEC104", "ListLinksResponse").FromString(bytes.fromhex("1001"))
        self.assertTrue(response.supports_communication_mode)
        self.assertFalse(response.supports_online_mode_switch)
        response.supports_online_mode_switch = True
        self.assertEqual(response.SerializeToString(), bytes.fromhex("10012001"))

    # 旧连接、无 TCP、实际标准、自动兼容四种情况可区分。运行诊断不进入配置。
    def test_iec104_runtime_mode_survives_status_delta_without_overwriting_config(self):
        link = self.message("IEC104", "LinkInfo").FromString(bytes.fromhex("1007"))
        self.assertFalse(link.HasField("mode_status"))
        link.config.communication_mode = 0
        self.assertEqual(link.config.SerializeToString(), bytes.fromhex("900100"))
        status = link.mode_status
        status.SetInParent()
        self.assertFalse(status.HasField("active_mode"))
        status.active_mode = 0
        self.assertTrue(status.HasField("active_mode"))
        status.active_mode = 1
        status.automatic = True
        status.last_auto_switch_unix_ms = 1700000000000
        status.last_auto_switch_reason = "S 帧确认号越界"
        status.counts.add(reason=status.last_auto_switch_reason, count=3)
        self.assertEqual(link.config.communication_mode, 0)
        link.ClearField("config")
        delta = self.message("IEC104", "ListLinkChangesResponse")(links=[link])
        row = type(delta).FromString(delta.SerializeToString()).links[0]
        self.assertFalse(row.HasField("config"))
        self.assertEqual(row.mode_status, status)
        self.assertNotIn("mode_status", self.message("IEC104", "PersistedLink").DESCRIPTOR.fields_by_name)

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
        self.assertEqual(service.methods[-2].name, "ReadVisiblePoints")
        self.assertFalse(service.methods[-2].server_streaming)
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

    # 分页独立追加，计数查询不携带整张路由表或现有接口的摘要。
    def test_data_center_page(self):
        method = self.service("DataCenter").methods[-1]
        self.assertEqual(method.name, "QueryPage")
        self.assertFalse(method.client_streaming or method.server_streaming)
        request = self.message("DataCenter", method.input_type.name)
        self.assertEqual(request(kind=request.ROUTES).SerializeToString(), bytes.fromhex("0803"))
        page = request.FromString(bytes.fromhex("08021064181422020708"))
        self.assertEqual((page.kind, page.offset, page.limit), (request.TAGS, 100, 20))
        self.assertEqual(list(page.conn_ids), [7, 8])
        self.assertEqual(request(endpoint_tags=["A"]).SerializeToString(), bytes.fromhex("720141"))
        self.assertEqual(request(kind=request.MODULES).SerializeToString(), bytes.fromhex("0805"))
        self.assertEqual(request(conn_names=["B"]).SerializeToString(), bytes.fromhex("7a0142"))
        count = self.message("DataCenter", method.output_type.name).FromString(bytes.fromhex("08ac02"))
        self.assertEqual(count.total, 300)
        self.assertEqual(len(count.routes), 0)

    # 原列表返回的配置继续用作编辑基线，分页摘要不能混入原有响应。
    def test_calc_and_workflow_windows_are_separate_from_full_lists(self):
        for protocol, noun in (("Calc", "Groups"), ("ControlOrchestrator", "Sequences")):
            with self.subTest(protocol=protocol):
                service = self.service(protocol)
                self.assertEqual(service.methods_by_name["List" + noun].output_type.name, "List" + noun + "Response")
                method = service.methods_by_name["Query" + noun]
                self.assertFalse(method.server_streaming or method.client_streaming)
                request = self.message(protocol, method.input_type.name)
                self.assertEqual(request(offset=7, limit=3).SerializeToString(), bytes.fromhex("08071003"))
                response = self.message(protocol, method.output_type.name)
                self.assertEqual(response(total=2, revision=8).SerializeToString(), bytes.fromhex("08021008"))
        self.assertNotIn("items", self.message("Calc", "CalcGroupSummary").DESCRIPTOR.fields_by_name)
