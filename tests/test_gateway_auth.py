import base64
import hashlib
import hmac
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from lk.gateway_auth import GatewayAuth, GatewayError

SECRET="test-only-"+ "x"*40
def signed(**changes):
    p=dict(userId=10,userRoles=["student","svc-mfc"],activeRole="student",identifierType="recordbook",identifier="TEST-1",targetService="mfc",exp=int(time.time())+299)
    p.update(changes)
    def b(x):return base64.urlsafe_b64encode(x).decode().rstrip("=")
    msg=b(b'{"alg":"HS256","typ":"JWT"}')+"."+b(json.dumps(p).encode())
    return msg+"."+b(hmac.new(SECRET.encode(),msg.encode(),hashlib.sha256).digest())

class TestGateway(unittest.TestCase):
    def test_signed_context(self):
        with tempfile.TemporaryDirectory() as d:
            f=Path(d)/"map.json"
            f.write_text(json.dumps({"10":{"TEST-1":{"person":"P10","program":"A"},"TEST-2":{"person":"P10","program":"B"}}}))
            with patch.dict(os.environ,{"SERVICE_TOKEN_SECRET":SECRET,"MFC_GATEWAY_IDENTITY_MAP":str(f)}):
                auth=GatewayAuth({"target_service":"mfc","staff_rules":[{"active_role":"aup","grant":"mfc-staff-test","role":"staff","identifier_type":"tabnum"},{"active_role":"service_admin","grant":"mfc-staff-test-admin","role":"admin","identifier_type":None}]})
                self.assertEqual(auth.identity(signed())["program"],"A")
                self.assertEqual(auth.identity(signed(identifier="TEST-2"))["program"],"B")
                self.assertEqual(auth.identity(signed(activeRole="aup",userRoles=["aup","svc-mfc","mfc-staff-test"],identifierType="tabnum",identifier="001"))["role"],"staff")
                self.assertEqual(auth.identity(signed(activeRole="service_admin",userRoles=["service_admin","svc-mfc","mfc-staff-test-admin"],identifierType=None,identifier=None))["role"],"admin")
                for t,status in [(None,401),(signed(targetService="wrong"),401),(signed(exp=1),401),(signed(activeRole=None),409),(signed(identifier="foreign"),409),(signed(userRoles=["student","svc-mfc","no-svc-mfc"]),403),(signed(activeRole="administrator",userRoles=["administrator","svc-mfc"],identifier=None,identifierType=None),403)]:
                    with self.subTest(status=status):
                        with self.assertRaises(GatewayError) as err:auth.identity(t)
                        self.assertEqual(err.exception.status,status)
