"""Copy to the isolated OA backend/tests package only alongside synthetic fixtures."""
import json
from pathlib import Path
from unittest.mock import patch

import httpx
from django.test import override_settings

from . import test_connectors as c


@override_settings(OA_CONNECTORS_ENABLED=True, OA_CONNECTORS_ENVIRONMENT='test')
class CrmReplay(c.APITestCase):
    submit = c.ConnectorsTest.submit
    credentials = c.ConnectorsTest.credentials

    def test_crm_replay(self):
        fixture = Path(__file__).parent
        events = json.loads((fixture / '09-task-events.json').read_text())
        registration = json.loads((fixture / 'source.example.json').read_text())
        self.source = c.Source.objects.create(
            name='CRM', source=registration['source'], organization=self.org,
            environment='test', credential_hash=c.make_password(c.SECRET))
        c.TaskRoute.objects.create(source=self.source, **registration['routes'][0])
        for ref, user in [('qa-a', 'owner'), ('qa-b', 'manager')]:
            c.PersonMapping.objects.create(source=self.source, user=self.users[user],
                                          person_ref=ref, scopes=['sales'])
        self.assertEqual(len(events), 8)
        for event in events:
            body = event['data']
            lookup = httpx.Response(200, json=body, request=httpx.Request('GET', 'https://crm.invalid'))
            with patch.dict('os.environ', {'OA_CONNECTOR_LOOKUP_CRM': 'fixture'}), \
                    patch('connectors.services.httpx.get', return_value=lookup) as fetch:
                response = self.submit(event)
                self.assertEqual(response.status_code, 202, response.data)
                receipt = c.process_receipt(response.data['receipt_id'])
                self.assertEqual(receipt.status, 'applied', receipt.error_code)
                task = c.ExternalTask.objects.get(source=self.source, task_id=body['task_id'])
                self.assertEqual(task.snapshot['status'], body['status'])
                self.assertEqual(task.revision, body['revision'])
                user = 'owner' if body['assignee_ref'] == 'qa-a' else 'manager'
                self.assertEqual(task.assignee_id, self.users[user].pk)
                if body['status'] in ('done', 'cancelled'):
                    fetch.assert_called_once()
                    self.assertEqual(fetch.call_args.args[0], registration['routes'][0]['lookup_url'].format(task_id=body['task_id']))
                if body['task_id'] == '72' and body['revision'] == 2:
                    self.assertEqual(self.client_for('owner').get(f'{c.TASKS}{task.pk}/open/').status_code, 404)
                self.assertEqual(self.submit(event).data['receipt_id'], str(receipt.id))
        self.assertEqual(c.ExternalTask.objects.filter(source=self.source).count(), 3)
