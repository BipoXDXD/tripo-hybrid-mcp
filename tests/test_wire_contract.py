"""HTTP wire regressions: local reference objects are not valid V3 input strings."""
import unittest
from unittest.mock import Mock
from tripo_studio_mcp.client import TripoClient
from tripo_studio_mcp.wire import to_wire_payload
from tripo_studio_mcp.protocol import ToolInputError

class WireContractTests(unittest.TestCase):
    def test_import_and_rig_refs_are_strings_at_http_boundary(self):
        client=object.__new__(TripoClient);client.request_json=Mock(return_value={'task_id':'fixture'})
        for endpoint,ref in [('/v3/models/import',{'file_token':'file_fixture'}),('/v3/animations/rig-check',{'task_id':'task_fixture'})]:
            client.post_operation(endpoint,{'input':ref})
            self.assertEqual(client.request_json.call_args.kwargs['body'],{'input':next(iter(ref.values()))})
            self.assertFalse(client.request_json.call_args.kwargs['idempotent_read'])
    def test_paid_model_and_inputs_serialized_without_changing_pricing_payload(self):
        original={'model_version':'P2-20260801','input':{'file_token':'file_fixture'},'texture':True}
        self.assertEqual(to_wire_payload('/v3/generation/image-to-model',original),{'model':'P2-20260801','input':'file_fixture','texture':True})
        self.assertIn('model_version',original)
    def test_multiview_preserves_sparse_slots_and_pads_to_four(self):
        self.assertEqual(to_wire_payload('/v3/generation/multiview-to-model',{'inputs':[{'file_token':'front'},{},{'file_token':'back'}]})['inputs'],['front','','back',''])
    def test_multiview_task_reference_is_not_flattened(self):
        payload={'inputs':[{'task_id':'multiview-fixture'}]}
        self.assertEqual(to_wire_payload('/v3/generation/multiview-to-model',payload),payload)
    def test_image_edit_arrays_and_texture_prompt(self):
        payload={'input':{'url':'https://example.com/a.png'},'inputs':[{'file_token':'image2'}]}
        self.assertEqual(to_wire_payload('/v3/generation/image-to-image',payload),{'input':'https://example.com/a.png','inputs':['image2']})
        guidance={'image':{'file_token':'ref'}}
        self.assertEqual(to_wire_payload('/v3/models/texture',{'input':{'task_id':'model'},'texture_prompt':guidance})['texture_prompt'],guidance)
    def test_unuploaded_files_and_conflicting_models_are_rejected(self):
        for payload in [{'input':{'file_path':'x.png'}},{'model':'x','model_version':'y'},{'input':{'task_id':'a','file_token':'b'}}]:
            with self.assertRaises(ToolInputError):to_wire_payload('/v3/models/import',payload)
