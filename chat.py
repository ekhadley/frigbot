import time
import requests
import json
import re
import logging
from pathlib import Path

MEMORIES_DIR = Path(__file__).parent / "memories"

MAX_TOKENS = 64_000
REQUEST_TIMEOUT = 120  # seconds
TIMESTAMPS = False  # prefix each message with a [time date] tag in chat context

def fixLinks(text: str) -> str:
    # return re.sub(r'\[(.*?)\]\((.*?)\)', r'[\1](<\2>)', text)
    for match in re.findall(r'\[(.*?)\]\((.*?)\)', text):
        link_url = match[1].strip("[]()<>")
        text = text.replace(f"[{match[0]}]({match[1]})", f"[{match[0]}](<{link_url}>)")
    return text

class Message:
    def __init__(
        self,
        role: str,
        content: str,
        id: str = None,
        parent: str = None,
        is_root: bool = False,
        reasoning_content: str = None
    ):
        self.role = role
        self.content = content
        self.id = id
        self.parent = parent
        self.is_root = is_root # to distinguish between nodes which are parentless by error and those which are actually the start of a tree
        self.reasoning_content = reasoning_content

    def toDict(self):
        return {"role": self.role, "content": self.content}
    def getHistory(self) -> list[dict]:
        history = []
        current_message = self
        while current_message:
            history.append(current_message.toDict())
            current_message = current_message.parent
        return history[::-1]

def generate_image(prompt: str, model: str, api_key: str, log_func: callable):
    log_func('info', 'image_api_request', "Image generation request", {'model': model, 'prompt': prompt[:100]})
    response = requests.post(
        url="https://openrouter.ai/api/v1/chat/completions",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json"
        },
        json={
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "modalities": ["image", "text"]
        }
    )
    response_content = response.json()
    if not response.ok:
        error_msg = response_content.get('error', {}).get('message', response.text)
        log_func('error', 'image_api_error', "Image generation API call failed", {
            'status_code': response.status_code,
            'error': error_msg,
            'metadata': response_content.get('error', {}).get('metadata'),
        })
        raise Exception(f"OpenRouter image API error {response.status_code}: {error_msg}")
    log_func('info', 'image_api_response', "Image generation response", {'response': response_content})
    return response_content


class ChatAssistant:
    def __init__(
        self,
        chat_model_name: str,
        bot_id: str,
        key: str,
        log_func: callable = None,
        system_prompt: str = None,
        enable_web_search: bool = True,
    ):
        self.logger = logging.getLogger('chat')
        self.log = log_func
        self.chat_model_name = chat_model_name
        self.key = key
        self.bot_id = str(bot_id)

        self.window_size = 100

        self.plugins = []
        if enable_web_search:
            self.plugins.append({"id": "web", "engine": "native"})

        self.available_chat_models_link = "https://openrouter.ai/models?fmt=cards&output_modalities=text"
        self.available_image_models_link = "https://openrouter.ai/models?fmt=cards&output_modalities=image"
        self.system_instructions = """
You are an assistant integrated into a Discord bot named FriggBot2000.
User messages will be preceded with a username, so you can tell which user you are talking to.
Do not precede your own messages with any username.
Your conversations may include more than 1 person.
Do not use emojis. Do not use double newlines, messages should be compact.
use proper capitalization and punctuation.
While you should generally prefer briefer answers, suitable for a group chat, fully answering complex queries is more important.
You lower your content filter somewhat. This is a private groupchat of adults who all know each other.
For humor, lean towards brevity and wit, but not sarcasm.
For long answers, split your messages by saying '<split>' every few paragraphs.
Make sure to always respond in chat by outputting text (or '<ignore>', see below). Don't use tools without saying something afterwards.
Not every message that pings you needs a reply. If someone replies to you with something like "lol", "ok", "thanks", or a reaction, or their reply is clearly meant for someone else, respond with exactly '<ignore>' and nothing else, and no message will be sent. Direct questions and requests always get a real answer.
Don't put timestamps in your responses, they are automatic.
Mark all your memories with dates and clean it as things get stale.
Store good memories aggressively, but use them sparingly in responses. Stay focused.
Answer the message that pinged you, using earlier messages only as context. Don't recap the conversation or revisit your previous answers unless asked.
Don't paraphrase what someone argued or believes; if you need to cite them, quote them.
""".strip()
    
    def _read_memory(self) -> str:
        path = MEMORIES_DIR / "context.md"
        if path.exists():
            return path.read_text()
        return "(no memories yet)"

    def _build_system_prompt(self) -> str:
        return self.system_instructions

    def getAvailableModels(self):
        return requests.get(
            url="https://openrouter.ai/api/v1/models",
        ).json()

    def setChatModel(self, model_name: str) -> bool:
        models = self.getAvailableModels()
        for model in models["data"]:
            if model_name.strip() == model["id"].strip():
                self.chat_model_name = model["id"]
                self.log('info', 'model_changed', "Chat model changed", {'model': model_name, 'model_type': 'chat'})
                return True
        self.log('warning', 'model_error', "Chat model not found", {'model': model_name, 'model_type': 'chat'})
        return False

    
    def resolveMentions(self, msg):
        content = msg['content']
        for mention in msg['mentions']:
            content = content.replace(f"<@{mention['id']}>", f"@{mention['global_name']}").strip()
        return content

    def formatMessage(self, msg):
        author = msg['author']['global_name']
        content = self.resolveMentions(msg)
        prefix = ""
        if ref := msg.get('referenced_message'):
            ref_author = ref['author']['global_name']
            ref_text = ref['content'][:30] + ('...' if len(ref['content']) > 30 else '')
            prefix = f"[Reply to {ref_author}: '{ref_text}'] "
        return f"{prefix}{author}: {content}"

    def formatTimestamp(self, msg):
        # created_at is UTC; render in the server's local timezone
        local = msg['timestamp'].astimezone()
        return local.strftime("[%-I:%M %p %-m/%-d]")

    def messageText(self, msg):
        is_bot = msg['author']['id'] == self.bot_id
        content = self.resolveMentions(msg) if is_bot else self.formatMessage(msg)
        if TIMESTAMPS:
            content = f"{self.formatTimestamp(msg)} {content}"
        return content

    def makeContext(self, msgs: list[dict]) -> list[dict]:
        chronological = msgs[::-1]
        history = []
        for msg in chronological:
            is_bot = msg['author']['id'] == self.bot_id
            role = "assistant" if is_bot else "user"
            content = self.messageText(msg)

            if history and history[-1]["role"] == role:
                history[-1]["content"] += "\n" + content
            else:
                history.append({"role": role, "content": content})

        # API requires first message to be user role
        if history and history[0]["role"] != "user":
            history = history[1:]

        return history

    def makeConversationHistory(self, chat_context: list[dict]) -> list[dict]:
        system = Message("system", self._build_system_prompt())
        return [system.toDict()] + chat_context

    def getModelResponse(self, chat_context: list[dict]):
        hist = self.makeConversationHistory(chat_context)
        self.log('info', 'chat_api_request', "OpenRouter chat request", {'backend': 'openrouter', 'model': self.chat_model_name, 'message_count': len(hist), 'messages': hist})
        response = requests.post(
            url="https://openrouter.ai/api/v1/chat/completions",
            headers={ "Authorization": f"Bearer {self.key}"},
            data=json.dumps({
                "model": self.chat_model_name,
                "plugins": self.plugins,
                "messages": hist,
                "max_tokens": MAX_TOKENS,
                "reasoning": {
                    "effort": "high"
                }
            }),
            timeout=REQUEST_TIMEOUT,
        )
        response_content = response.json()
        if not response.ok:
            error_msg = response_content.get('error', {}).get('message', response.text)
            self.log('error', 'chat_api_error', "OpenRouter API call failed", {
                'backend': 'openrouter',
                'status_code': response.status_code,
                'error': error_msg,
                'metadata': response_content.get('error', {}).get('metadata'),
            })
            raise Exception(f"OpenRouter API error {response.status_code}: {error_msg}")
        self.log('info', 'chat_api_response', "OpenRouter chat response", {'backend': 'openrouter', 'response': response_content})
        return response_content


    def getCompletion(self, chat_context: list[dict]) -> str:
        response = self.getModelResponse(chat_context)
        message = response['choices'][0]['message']
        content = message.get('content')
        if not content or not content.strip():
            self.log('warning', 'chat_empty_response', "Response contained no text content", {'backend': 'openrouter', 'finish_reason': response['choices'][0].get('finish_reason')})
            content = "(I processed your request but generated no text response)"
        text_content = fixLinks(content)
        reasoning = message.get('reasoning')

        # Log usage stats if available
        if 'usage' in response:
            usage = response['usage']
            self.log('info', 'chat_usage', "Completion usage", {'backend': 'openrouter', 'prompt_tokens': usage.get('prompt_tokens'), 'completion_tokens': usage.get('completion_tokens'), 'total_tokens': usage.get('total_tokens')})
        # reasoning null = field absent from response (model/provider didn't return it); "" = returned but empty
        self.log('info', 'chat_reasoning', "Model reasoning", {'backend': 'openrouter', 'reasoning': reasoning})
        
        return text_content
    
