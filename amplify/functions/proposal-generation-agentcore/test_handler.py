"""Unit tests for the proposal generation initiator (no AWS calls)."""
import io
import json
import os
import sys
from unittest.mock import MagicMock, patch

from botocore.exceptions import ClientError

os.environ.setdefault('AWS_DEFAULT_REGION', 'us-east-1')
os.environ.setdefault('AWS_REGION', 'us-east-1')
os.environ.setdefault('PROPOSALS_TABLE', 'test-proposals-table')
os.environ.setdefault('GRAPHQL_API_ID', 'test-api')
os.environ.setdefault('BEDROCK_AGENTCORE_REGION', 'us-east-1')
os.environ.setdefault('AGENT_ARN_EXPORT_NAME', 'test-export')

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import handler  # noqa: E402


def _event(identity=True, **input_overrides):
    payload = {'proposalId': 'p-1', 'grantId': 'g-1', 'grantInfo': {'title': 't'}, 'selectedDocuments': []}
    payload.update(input_overrides)
    event = {'arguments': {'input': json.dumps(payload)}}
    if identity:
        event['identity'] = {'sub': 'user-1'}
    return event


def _run(event, put_side_effect=None):
    table = MagicMock()
    if put_side_effect is not None:
        table.put_item.side_effect = put_side_effect
    agentcore = MagicMock()
    agentcore.invoke_agent_runtime.return_value = {'response': io.BytesIO(b'{"status": "STARTED"}')}
    with patch.object(handler, 'table', table), \
         patch.object(handler, 'GUARDRAIL_ID', ''), \
         patch.object(handler, 'discover_appsync_endpoint', return_value='https://example.invalid/graphql'), \
         patch.object(handler, 'get_proposal_generation_agent_arn', return_value='arn:agent'), \
         patch.object(handler, '_get_bedrock_agentcore', return_value=agentcore):
        return handler.lambda_handler(event, None), table, agentcore


def test_unauthenticated_request_is_refused_and_writes_nothing():
    result, table, agentcore = _run(_event(identity=False))
    assert result['status'] == 'failed' and 'Authentication required' in result['error']
    table.put_item.assert_not_called()
    table.update_item.assert_not_called()
    agentcore.invoke_agent_runtime.assert_not_called()


def test_put_is_conditional_on_ownership_and_status_is_upper_case():
    result, table, agentcore = _run(_event())
    kwargs = table.put_item.call_args.kwargs
    assert 'attribute_not_exists(id) OR userId = :uid' == kwargs['ConditionExpression']
    assert kwargs['ExpressionAttributeValues'] == {':uid': 'user-1'}
    assert kwargs['Item']['status'] == 'PROCESSING' and kwargs['Item']['userId'] == 'user-1'
    assert result['proposalId'] == 'p-1' and 'error' not in result
    agentcore.invoke_agent_runtime.assert_called_once()


def test_existing_proposal_of_another_user_is_not_overwritten():
    denied = ClientError({'Error': {'Code': 'ConditionalCheckFailedException', 'Message': 'x'}}, 'PutItem')
    result, table, agentcore = _run(_event(), put_side_effect=denied)
    assert result['status'] == 'FAILED' and 'already exists' in result['error']
    agentcore.invoke_agent_runtime.assert_not_called()
    table.update_item.assert_not_called()


def test_null_grant_info_and_documents_do_not_crash():
    result, _, agentcore = _run(_event(grantInfo=None, selectedDocuments=None))
    assert 'error' not in result
    sent = json.loads(agentcore.invoke_agent_runtime.call_args.kwargs['payload'])
    assert sent['grantInfo'] == {} and sent['selectedDocuments'] == []


def test_failure_is_recorded_only_on_the_callers_own_record():
    result, table, _ = _run(_event(), put_side_effect=RuntimeError('boom'))
    assert result['status'] == 'failed'
    kwargs = table.update_item.call_args.kwargs
    assert kwargs['ConditionExpression'] == 'userId = :owner'
    assert kwargs['ExpressionAttributeValues'][':owner'] == 'user-1'
    assert kwargs['ExpressionAttributeValues'][':status'] == 'FAILED'
    assert 'errorMessage = :error' in kwargs['UpdateExpression']
