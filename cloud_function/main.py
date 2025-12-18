"""
Gmail Sync Engine - Cloud Function with Pub/Sub

Handles all 3 use cases:
- UC1: Email to one user → synced to all team members
- UC2: Reply → synced to all team members IN SAME THREAD
- UC3: Email to multiple users → no duplicates, only non-recipients get copy
"""

import base64
import json
import os
from email.mime.text import MIMEText
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from google.cloud import secretmanager
from google.cloud import firestore

PROJECT_ID = os.environ.get('GCP_PROJECT_ID', 'sync-engine-replica')

TEAM_MEMBERS = [
    {"name": "B", "email": "ifham.siddiqui08@gmail.com", "token_secret": "gmail-token-B"},
    {"name": "C", "email": "ifham.siddiqui.work@gmail.com", "token_secret": "gmail-token-C"},
]

SYNC_LABEL = "Training Exercise"
SUBJECT_FILTER = "Training Exercise"


class GmailSyncEngine:
    def __init__(self):
        self.services = {}
        self.secret_client = secretmanager.SecretManagerServiceClient()
        self.firestore_client = firestore.Client(project=PROJECT_ID)
    
    def _get_secret(self, secret_name):
        """Retrieve secret from Secret Manager"""
        name = f"projects/{PROJECT_ID}/secrets/{secret_name}/versions/latest"
        response = self.secret_client.access_secret_version(request={"name": name})
        return response.payload.data.decode('UTF-8')
    
    def _save_secret(self, secret_name, data):
        """Save/update secret in Secret Manager"""
        parent = f"projects/{PROJECT_ID}/secrets/{secret_name}"
        self.secret_client.add_secret_version(
            request={"parent": parent, "payload": {"data": data.encode('UTF-8')}}
        )
    
    def get_gmail_service(self, member):
        email = member['email']
        
        if email in self.services:
            return self.services[email]
        
        try:
            token_data = json.loads(self._get_secret(member['token_secret']))
            creds = Credentials(
                token=token_data.get('token'),
                refresh_token=token_data.get('refresh_token'),
                token_uri=token_data.get('token_uri', 'https://oauth2.googleapis.com/token'),
                client_id=token_data.get('client_id'),
                client_secret=token_data.get('client_secret'),
                scopes=token_data.get('scopes', ['https://www.googleapis.com/auth/gmail.modify'])
            )
            
            if creds.expired and creds.refresh_token:
                creds.refresh(Request())
                token_data['token'] = creds.token
                self._save_secret(member['token_secret'], json.dumps(token_data))
            
            service = build('gmail', 'v1', credentials=creds)
            self.services[email] = service
            return service
            
        except Exception as e:
            print(f"Failed to get service for {email}: {e}")
            raise
    
    def get_or_create_label(self, service, label_name):
        labels = service.users().labels().list(userId='me').execute().get('labels', [])
        
        for label in labels:
            if label['name'] == label_name:
                return label['id']
        
        created = service.users().labels().create(
            userId='me', body={'name': label_name}
        ).execute()
        return created['id']
    
    def get_message_details(self, service, message_id):
        return service.users().messages().get(
            userId='me', id=message_id, format='full'
        ).execute()
    
    def extract_header(self, headers, name):
        """Extract a specific header value"""
        for header in headers:
            if header['name'].lower() == name.lower():
                return header['value']
        return None
    
    def should_sync_email(self, message):
        """Check if email should be synced based on subject"""
        headers = message.get('payload', {}).get('headers', [])
        subject = self.extract_header(headers, 'Subject') or ''
        return SUBJECT_FILTER in subject
    
    def is_already_synced(self, message):
        """Check if email already has the sync label"""
        label_ids = message.get('labelIds', [])
        for label_id in label_ids:
            if SYNC_LABEL.lower() in label_id.lower():
                return True
        return False
    
    def is_reply(self, headers):
        """Check if this is a reply email"""
        in_reply_to = self.extract_header(headers, 'In-Reply-To')
        references = self.extract_header(headers, 'References')
        subject = self.extract_header(headers, 'Subject') or ''
        return bool(in_reply_to or references or subject.lower().startswith('re:'))
    
    def get_base_subject(self, subject):
        """Remove Re:/Fwd: prefixes to get base subject for thread matching"""
        import re
        return re.sub(r'^(re:|fwd:|fw:)\s*', '', subject, flags=re.IGNORECASE).strip()
    
    def save_thread_mapping(self, rfc_message_id, user_email, thread_id):
        """
        Save thread mapping: RFC Message-ID → thread_id for each user
        This allows us to find the correct thread when a reply comes in
        """
        if not rfc_message_id:
            return
        
        # Clean the message ID for use as document ID
        safe_msg_id = rfc_message_id.replace('<', '').replace('>', '').replace('/', '_').replace('@', '_')[:200]
        doc_id = f"{safe_msg_id}_{user_email.replace('.', '_').replace('@', '_')}"
        
        doc_ref = self.firestore_client.collection('email_threads').document(doc_id)
        doc_ref.set({
            'rfc_message_id': rfc_message_id,
            'user_email': user_email,
            'thread_id': thread_id,
            'updated_at': firestore.SERVER_TIMESTAMP
        }, merge=True)
        print(f"    Saved thread mapping: {rfc_message_id[:50]}... → {thread_id} for {user_email}")
    
    def get_thread_for_user_by_parent(self, user_email, in_reply_to, references):
        """
        Find the thread ID for a user by looking up the parent message ID
        Uses In-Reply-To header or References header to find the parent
        """
        # First try In-Reply-To (direct parent)
        parent_ids = []
        if in_reply_to:
            parent_ids.append(in_reply_to.strip())
        
        # Also try References (chain of message IDs, last one is immediate parent)
        if references:
            refs = references.split()
            parent_ids.extend(refs)
        
        for parent_msg_id in parent_ids:
            safe_msg_id = parent_msg_id.replace('<', '').replace('>', '').replace('/', '_').replace('@', '_')[:200]
            doc_id = f"{safe_msg_id}_{user_email.replace('.', '_').replace('@', '_')}"
            
            doc_ref = self.firestore_client.collection('email_threads').document(doc_id)
            doc = doc_ref.get()
            if doc.exists:
                thread_id = doc.to_dict().get('thread_id')
                print(f"    Found thread via parent {parent_msg_id[:40]}... → {thread_id}")
                return thread_id
        
        print(f"    No thread found for parent message IDs: {parent_ids[:2]}...")
        return None
    
    def create_email_message(
        self,
        from_email,
        to_email,
        subject,
        body,
        in_reply_to=None,
        references=None,
        message_id=None,
    ):
        """Create email message for insertion with optional threading headers"""
        message = MIMEText(body)
        message['to'] = to_email
        message['from'] = from_email
        message['subject'] = subject
        
        # Critical for cross-mailbox threading:
        # Keep the original RFC Message-ID so replies reference the same parent everywhere.
        if message_id:
            message['Message-ID'] = message_id

        if in_reply_to:
            message['In-Reply-To'] = in_reply_to
        if references:
            message['References'] = references
        
        return {'raw': base64.urlsafe_b64encode(message.as_bytes()).decode('utf-8')}
    
    def extract_body(self, payload):
        """Extract body text from message payload"""
        if 'parts' in payload:
            for part in payload['parts']:
                if part['mimeType'] == 'text/plain':
                    data = part['body'].get('data')
                    if data:
                        return base64.urlsafe_b64decode(data).decode('utf-8')
        else:
            data = payload.get('body', {}).get('data')
            if data:
                return base64.urlsafe_b64decode(data).decode('utf-8')
        return ""
    
    def extract_email_address(self, email_str):
        """Extract clean email from 'Name <email>' format"""
        if '<' in email_str:
            return email_str.split('<')[1].split('>')[0].lower().strip()
        return email_str.lower().strip()
    
    def is_already_synced_to_user(self, member_email, message_id_header):
        """Check Firestore if this message was already synced to this user"""
        if not message_id_header:
            return False
        
        # Create a safe document ID from message_id
        safe_id = message_id_header.replace('<', '').replace('>', '').replace('/', '_')[:500]
        doc_ref = self.firestore_client.collection('synced_messages').document(f"{safe_id}_{member_email}")
        return doc_ref.get().exists
    
    def mark_as_synced(self, member_email, message_id_header):
        """Mark message as synced to user in Firestore"""
        if not message_id_header:
            return
        
        safe_id = message_id_header.replace('<', '').replace('>', '').replace('/', '_')[:500]
        doc_ref = self.firestore_client.collection('synced_messages').document(f"{safe_id}_{member_email}")
        doc_ref.set({
            'message_id': message_id_header,
            'user_email': member_email,
            'synced_at': firestore.SERVER_TIMESTAMP
        })
    
    def sync_email_to_team(self, original_email, recipient_member):
        """Sync email to all team members (handles UC1, UC2, UC3)"""
        headers = original_email.get('payload', {}).get('headers', [])
        subject = self.extract_header(headers, 'Subject') or ''
        from_email = self.extract_header(headers, 'From') or ''
        to_email = self.extract_header(headers, 'To') or ''
        cc_email = self.extract_header(headers, 'Cc') or ''
        message_id_header = self.extract_header(headers, 'Message-ID')
        in_reply_to = self.extract_header(headers, 'In-Reply-To')
        references = self.extract_header(headers, 'References')
        body = self.extract_body(original_email.get('payload', {}))
        original_thread_id = original_email.get('threadId')
        
        base_subject = self.get_base_subject(subject)
        is_reply = self.is_reply(headers)
        
        print(f"Syncing: '{subject}' | Reply: {is_reply} | MsgID: {message_id_header}")
        
        original_recipients = set()
        original_recipients.add(recipient_member['email'].lower())
        
        for email in to_email.split(','):
            original_recipients.add(self.extract_email_address(email))
        
        for email in cc_email.split(','):
            addr = self.extract_email_address(email)
            if addr:
                original_recipients.add(addr)
        
        sender_email = self.extract_email_address(from_email)
        original_recipients.add(sender_email)
        
        print(f"  Original recipients: {original_recipients}")
        print(f"  In-Reply-To: {in_reply_to}")
        print(f"  References: {references}")
        
        # Use RFC Message-ID (from header) as the key, not Gmail message ID
        if original_thread_id and message_id_header:
            print(f"  Saving thread mapping for original recipient {recipient_member['email']}")
            self.save_thread_mapping(
                message_id_header,  # RFC Message-ID header
                recipient_member['email'], 
                original_thread_id
            )
        
        for member in TEAM_MEMBERS:
            member_email = member['email']
            
            if member_email.lower() in original_recipients:
                print(f"  Skip {member['name']} (original recipient/sender)")
                continue
            
            try:
                service = self.get_gmail_service(member)
                
                # DUPLICATE CHECK 1: Firestore (fast, prevents race conditions)
                if self.is_already_synced_to_user(member_email, message_id_header):
                    print(f"  Skip {member['name']} (Firestore: already synced)")
                    continue
                
                # DUPLICATE CHECK 2: Gmail's Message-ID (authoritative)
                if message_id_header:
                    query = f'rfc822msgid:{message_id_header}'
                    existing = service.users().messages().list(
                        userId='me', q=query, maxResults=1
                    ).execute()
                    
                    if existing.get('messages'):
                        print(f"  Skip {member['name']} (Gmail: already has email)")
                        self.mark_as_synced(member_email, message_id_header)
                        continue
                
                # Mark as synced now to prevent race conditions
                self.mark_as_synced(member_email, message_id_header)
                
                # Find the existing thread when this is a reply
                target_thread_id = None
                if is_reply:
                    print(f"  Looking up thread for {member['name']}...")
                    target_thread_id = self.get_thread_for_user_by_parent(
                        member_email, in_reply_to, references
                    )
                    if target_thread_id:
                        print(f"  ✓ Found thread {target_thread_id} for {member['name']}")
                    else:
                        print(f"  ⚠ No thread found for {member['name']}")
                
                # Create message (preserve Message-ID so threading works across mailboxes)
                message_body = self.create_email_message(
                    from_email, member_email, subject, body,
                    in_reply_to=in_reply_to,
                    references=references,
                    message_id=message_id_header,
                )
                message_body['labelIds'] = ['INBOX']
                
                if target_thread_id:
                    message_body['threadId'] = target_thread_id
                
                inserted = service.users().messages().insert(
                    userId='me', body=message_body
                ).execute()
                
                label_id = self.get_or_create_label(service, SYNC_LABEL)
                service.users().messages().modify(
                    userId='me', id=inserted['id'],
                    body={'addLabelIds': [label_id]}
                ).execute()
                
                if inserted.get('threadId') and message_id_header:
                    self.save_thread_mapping(
                        message_id_header,
                        member_email, 
                        inserted['threadId']
                    )
                
                print(f"  ✓ Synced to {member['name']} (thread: {inserted.get('threadId')})")
                
            except Exception as e:
                print(f"  ✗ Failed {member['name']}: {e}")
                import traceback
                traceback.print_exc()
        
        try:
            original_service = self.get_gmail_service(recipient_member)
            label_id = self.get_or_create_label(original_service, SYNC_LABEL)
            original_service.users().messages().modify(
                userId='me', id=original_email['id'],
                body={'addLabelIds': [label_id]}
            ).execute()
            print(f"  ✓ Label added to original")
        except Exception as e:
            print(f"  ✗ Label error: {e}")


sync_engine = None


def get_sync_engine():
    global sync_engine
    if sync_engine is None:
        sync_engine = GmailSyncEngine()
    return sync_engine


def gmail_sync_handler(event, context):
    """Cloud Function triggered by Pub/Sub"""
    print(f"Event: {context.event_id}")
    
    try:
        if 'data' not in event:
            return 'No data', 200
        
        pubsub_data = base64.b64decode(event['data']).decode('utf-8')
        notification = json.loads(pubsub_data)
        
        email_address = notification.get('emailAddress', '').lower()
        history_id = notification.get('historyId')
        
        print(f"Notification: {email_address}, history: {history_id}")
        
        if not email_address:
            return 'Missing email', 200
        
        recipient_member = None
        for member in TEAM_MEMBERS:
            if member['email'].lower() == email_address:
                recipient_member = member
                break
        
        if not recipient_member:
            print(f"Not a team member: {email_address}")
            return 'Not team member', 200
        
        engine = get_sync_engine()
        service = engine.get_gmail_service(recipient_member)
        
        print("Checking recent messages (INBOX + SENT)...")
        
        try:
            inbox_results = service.users().messages().list(
                userId='me',
                labelIds=['INBOX'],
                maxResults=5
            ).execute()
            
            sent_results = service.users().messages().list(
                userId='me',
                labelIds=['SENT'],
                maxResults=5
            ).execute()
            
            recent_msgs = inbox_results.get('messages', []) + sent_results.get('messages', [])
            print(f"Found {len(inbox_results.get('messages', []))} inbox + {len(sent_results.get('messages', []))} sent messages")
            
            for msg_info in recent_msgs:
                msg = service.users().messages().get(
                    userId='me', 
                    id=msg_info['id'], 
                    format='metadata',
                    metadataHeaders=['Subject', 'From']
                ).execute()
                
                headers = msg.get('payload', {}).get('headers', [])
                subject = ''
                from_addr = ''
                for h in headers:
                    if h['name'] == 'Subject':
                        subject = h['value']
                    if h['name'] == 'From':
                        from_addr = h['value']
                
                labels = msg.get('labelIds', [])
                print(f"  - Subject: '{subject}' | From: {from_addr} | Labels: {labels}")
                
                if SUBJECT_FILTER in subject:
                    print(f"    ^ MATCHES FILTER!")
                    
                    has_label = any(SYNC_LABEL.lower() in l.lower() for l in labels)
                    if has_label:
                        print(f"    Already labeled, skipping")
                        continue
                    
                    full_message = engine.get_message_details(service, msg_info['id'])
                    print(f"    Syncing this message...")
                    engine.sync_email_to_team(full_message, recipient_member)
                    
        except Exception as e:
            print(f"Error processing: {e}")
            import traceback
            traceback.print_exc()
        
        return 'OK', 200
        
    except Exception as e:
        print(f"Error: {e}")
        import traceback
        traceback.print_exc()
        return f'Error: {e}', 500


def setup_gmail_watch(request):
    topic_name = f"projects/{PROJECT_ID}/topics/gmail-notifications"
    
    engine = get_sync_engine()
    results = []
    
    for member in TEAM_MEMBERS:
        try:
            service = engine.get_gmail_service(member)
            
            # Watch label changes so replies trigger notifications
            watch_response = service.users().watch(
                userId='me',
                body={
                    'topicName': topic_name
                }
            ).execute()
            
            results.append({
                'email': member['email'],
                'status': 'success',
                'expiration': watch_response.get('expiration')
            })
            print(f"✓ Watch: {member['email']}")
            
        except Exception as e:
            results.append({
                'email': member['email'],
                'status': 'error',
                'error': str(e)
            })
            print(f"✗ Watch failed: {member['email']}: {e}")
    
    return json.dumps(results, indent=2), 200, {'Content-Type': 'application/json'}


def renew_watches(event, context):
    topic_name = f"projects/{PROJECT_ID}/topics/gmail-notifications"
    engine = get_sync_engine()
    
    for member in TEAM_MEMBERS:
        try:
            service = engine.get_gmail_service(member)
            try:
                service.users().stop(userId='me').execute()
            except:
                pass
            
            service.users().watch(
                userId='me',
                body={
                    'topicName': topic_name,
                    'labelIds': ['INBOX'],
                    'labelFilterAction': 'include'
                }
            ).execute()
            print(f"✓ Renewed: {member['email']}")
        except Exception as e:
            print(f"✗ Renew failed: {member['email']}: {e}")
    
    return 'OK'
