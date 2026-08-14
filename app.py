#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
anynines (a9s) 代理节点 —— VLESS / Trojan / Shadowsocks over WebSocket

纯 Python 实现（aiohttp），设计目标：
  * 无 Nezha Agent、无第三方闭源二进制（已移除 main.so）
  * 无硬编码凭证（a9s 账号通过 GitHub Secrets 注入）
  * 保活默认关闭；开启时为「自 ping 自身域名」，不泄露 URL 给任何第三方
  * 所有配置项均可通过环境变量 / manifest.yml 覆盖

注意：本文件是代理中继入口本身。VLESS/Trojan/SS 的「出站流量」
      由你自己的客户端经此 WebSocket 隧道转发，平台侧只看到一条到本服务的 WS 连接。
"""

import os
import asyncio
import logging
import ipaddress
import struct
import hashlib
import base64
import uuid as uuidlib
import aiohttp
from aiohttp import web

# ==================== 环境变量 ====================
RAW_UUID = (os.environ.get('UUID', '') or '').strip()
if not RAW_UUID:
    # 未设置则生成随机 UUID（仅用于临时测试；稳定节点务必在 manifest.yml 设置固定 UUID）
    RAW_UUID = str(uuidlib.uuid4())
    print(f"[WARN] UUID 未设置，已生成临时 UUID: {RAW_UUID}（生产环境请在 manifest.yml 设置固定 UUID）")

UUID = RAW_UUID
SUB_PATH = (os.environ.get('SUB_PATH', 'sub') or '').strip().lstrip('/')  # 订阅路径 token
if not SUB_PATH:
    SUB_PATH = 'sub'
NAME = (os.environ.get('NAME', 'Anynines') or '').strip() or 'Anynines'
WSPATH = (os.environ.get('WSPATH', '') or '').strip() or UUID[:8]   # WebSocket 路径
DOMAIN = (os.environ.get('DOMAIN', '') or '').strip()              # 部署后自动注入
ARGO_DOMAIN = (os.environ.get('ARGO_DOMAIN', '') or '').strip()    # Cloudflare Argo 隧道域名
PUBLIC_DOMAIN = ARGO_DOMAIN or DOMAIN                              # 优先用 Argo 域名作为订阅域名
CFPORT = int(os.environ.get('CFPORT') or os.environ.get('PORT') or 443)
PORT = int(os.environ.get('ARGO_PORT') or os.environ.get('SERVER_PORT') or os.environ.get('PORT') or 3000)
A9S_PORT = int(os.environ.get('PORT') or 0)   # a9s 平台分配的端口（用于平台健康检查/默认路由，可能与监听端口不同）
AUTO_ACCESS = (os.environ.get('AUTO_ACCESS', '') or '').strip().lower() == 'true'  # 自保活
DEBUG = (os.environ.get('DEBUG', '') or '').strip().lower() == 'true'

# ==================== 全局状态 ====================
CurrentDomain = DOMAIN
CurrentPort = 443
Tls = 'tls'
ISP = ''

DNS_SERVERS = ['8.8.4.4', '1.1.1.1']
BLOCKED_DOMAINS = [
    'speedtest.net', 'fast.com', 'speedtest.cn', 'speed.cloudflare.com',
    'speedof.me', 'testmy.net', 'bandwidth.place', 'speed.io',
    'librespeed.org', 'speedcheck.org',
]

log_level = logging.DEBUG if DEBUG else logging.INFO
logging.basicConfig(level=log_level, format='%(asctime)s - %(levelname)s - %(message)s')
logging.getLogger('aiohttp.access').setLevel(logging.WARNING)
logging.getLogger('aiohttp.server').setLevel(logging.WARNING)
logging.getLogger('aiohttp.client').setLevel(logging.WARNING)
logger = logging.getLogger(__name__)


# ==================== 工具函数 ====================
def is_blocked_domain(host: str) -> bool:
    if not host:
        return False
    h = host.lower()
    return any(h == b or h.endswith('.' + b) for b in BLOCKED_DOMAINS)


async def get_isp():
    global ISP
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get('https://api.ip.sb/geoip',
                                   headers={'User-Agent': 'Mozilla/5.0'}, timeout=3) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    ISP = f"{data.get('country_code', '')}-{data.get('isp', '')}".replace(' ', '_')
                    return
    except Exception:
        pass
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get('http://ip-api.com/json',
                                   headers={'User-Agent': 'Mozilla/5.0'}, timeout=3) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    ISP = f"{data.get('countryCode', '')}-{data.get('org', '')}".replace(' ', '_')
                    return
    except Exception:
        pass
    ISP = 'Unknown'


async def get_ip():
    global CurrentDomain, Tls, CurrentPort
    if PUBLIC_DOMAIN:
        # 使用 Cloudflare Argo 隧道域名作为对外订阅域名（节点经 CF 边缘进出）
        CurrentDomain = PUBLIC_DOMAIN
        Tls = 'tls'
        CurrentPort = CFPORT
        return
    if not DOMAIN or DOMAIN == 'your-domain.com':
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get('https://api-ipv4.ip.sb/ip', timeout=5) as resp:
                    if resp.status == 200:
                        ip = (await resp.text()).strip()
                        CurrentDomain = ip
                        Tls = 'none'
                        CurrentPort = PORT
                        return
        except Exception as e:
            logger.error(f'Failed to get IP: {e}')
        CurrentDomain = 'change-your-domain.com'
        Tls = 'tls'
        CurrentPort = 443
    else:
        CurrentDomain = DOMAIN
        Tls = 'tls'
        CurrentPort = 443


async def resolve_host(host: str) -> str:
    try:
        ipaddress.ip_address(host)
        return host
    except ValueError:
        pass
    for dns_server in DNS_SERVERS:
        try:
            async with aiohttp.ClientSession() as session:
                url = f'https://dns.google/resolve?name={host}&type=A'
                async with session.get(url, timeout=5) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        if data.get('Status') == 0 and data.get('Answer'):
                            for answer in data['Answer']:
                                if answer.get('type') == 1:
                                    return answer.get('data')
        except Exception:
            continue
    return host  # 解析失败时返回原始域名


# ==================== 代理处理器 ====================
class ProxyHandler:
    def __init__(self, uuid: str):
        self.uuid = uuid
        self.uuid_bytes = bytes.fromhex(uuid)

    async def handle_vless(self, websocket, first_msg: bytes) -> bool:
        try:
            if len(first_msg) < 18 or first_msg[0] != 0:
                return False
            if first_msg[1:17] != self.uuid_bytes:
                return False

            i = first_msg[17] + 19
            if i + 3 > len(first_msg):
                return False

            port = struct.unpack('!H', first_msg[i:i + 2])[0]
            i += 2
            atyp = first_msg[i]
            i += 1

            host = ''
            if atyp == 1:  # IPv4
                if i + 4 > len(first_msg):
                    return False
                host = '.'.join(str(b) for b in first_msg[i:i + 4])
                i += 4
            elif atyp == 2:  # 域名
                if i >= len(first_msg):
                    return False
                host_len = first_msg[i]
                i += 1
                if i + host_len > len(first_msg):
                    return False
                host = first_msg[i:i + host_len].decode()
                i += host_len
            elif atyp == 3:  # IPv6
                if i + 16 > len(first_msg):
                    return False
                host = ':'.join(f'{(first_msg[j] << 8) + first_msg[j + 1]:04x}'
                                for j in range(i, i + 16, 2))
                i += 16
            else:
                return False

            if is_blocked_domain(host):
                await websocket.close()
                return False

            await websocket.send_bytes(bytes([0, 0]))
            resolved_host = await resolve_host(host)

            try:
                reader, writer = await asyncio.open_connection(resolved_host, port)
                if i < len(first_msg):
                    writer.write(first_msg[i:])
                    await writer.drain()

                async def forward_ws_to_tcp():
                    try:
                        async for msg in websocket:
                            if msg.type == aiohttp.WSMsgType.BINARY:
                                writer.write(msg.data)
                                await writer.drain()
                    except Exception:
                        pass
                    finally:
                        try:
                            writer.close()
                            await writer.wait_closed()
                        except Exception:
                            pass

                async def forward_tcp_to_ws():
                    try:
                        while True:
                            data = await reader.read(4096)
                            if not data:
                                break
                            await websocket.send_bytes(data)
                    except Exception:
                        pass

                await asyncio.gather(forward_ws_to_tcp(), forward_tcp_to_ws())
            except Exception as e:
                if DEBUG:
                    logger.error(f"Connection error: {e}")
            return True
        except Exception as e:
            if DEBUG:
                logger.error(f"VLESS handler error: {e}")
            return False

    async def handle_trojan(self, websocket, first_msg: bytes) -> bool:
        try:
            if len(first_msg) < 58:
                return False
            received_hash_bytes = first_msg[:56]

            hash_obj1 = hashlib.sha224()
            hash_obj1.update(self.uuid.encode())
            expected_hash_hex1 = hash_obj1.hexdigest()

            standard_uuid = UUID
            hash_obj2 = hashlib.sha224()
            hash_obj2.update(standard_uuid.encode())
            expected_hash_hex2 = hash_obj2.hexdigest()

            received_hash_hex = received_hash_bytes.decode('ascii', errors='ignore')
            if received_hash_hex != expected_hash_hex1 and received_hash_hex != expected_hash_hex2:
                return False

            offset = 56
            if first_msg[offset:offset + 2] == b'\r\n':
                offset += 2
            cmd = first_msg[offset]
            if cmd != 1:
                return False
            offset += 1

            atyp = first_msg[offset]
            offset += 1

            host = ''
            if atyp == 1:
                host = '.'.join(str(b) for b in first_msg[offset:offset + 4])
                offset += 4
            elif atyp == 3:
                host_len = first_msg[offset]
                offset += 1
                host = first_msg[offset:offset + host_len].decode()
                offset += host_len
            elif atyp == 4:
                host = ':'.join(f'{(first_msg[j] << 8) + first_msg[j + 1]:04x}'
                                for j in range(offset, offset + 16, 2))
                offset += 16
            else:
                return False

            port = struct.unpack('!H', first_msg[offset:offset + 2])[0]
            offset += 2
            if first_msg[offset:offset + 2] == b'\r\n':
                offset += 2

            if is_blocked_domain(host):
                await websocket.close()
                return False

            resolved_host = await resolve_host(host)
            try:
                reader, writer = await asyncio.open_connection(resolved_host, port)
                if offset < len(first_msg):
                    writer.write(first_msg[offset:])
                    await writer.drain()

                async def forward_ws_to_tcp():
                    try:
                        async for msg in websocket:
                            if msg.type == aiohttp.WSMsgType.BINARY:
                                writer.write(msg.data)
                                await writer.drain()
                    except Exception:
                        pass
                    finally:
                        try:
                            writer.close()
                            await writer.wait_closed()
                        except Exception:
                            pass

                async def forward_tcp_to_ws():
                    try:
                        while True:
                            data = await reader.read(4096)
                            if not data:
                                break
                            await websocket.send_bytes(data)
                    except Exception:
                        pass

                await asyncio.gather(forward_ws_to_tcp(), forward_tcp_to_ws())
            except Exception as e:
                if DEBUG:
                    logger.error(f"Connection error: {e}")
            return True
        except Exception as e:
            if DEBUG:
                logger.error(f"Trojan handler error: {e}")
            return False

    async def handle_shadowsocks(self, websocket, first_msg: bytes) -> bool:
        try:
            if len(first_msg) < 7:
                return False
            offset = 0
            atyp = first_msg[offset]
            offset += 1

            host = ''
            if atyp == 1:
                if offset + 4 > len(first_msg):
                    return False
                host = '.'.join(str(b) for b in first_msg[offset:offset + 4])
                offset += 4
            elif atyp == 3:
                if offset >= len(first_msg):
                    return False
                host_len = first_msg[offset]
                offset += 1
                if offset + host_len > len(first_msg):
                    return False
                host = first_msg[offset:offset + host_len].decode()
                offset += host_len
            elif atyp == 4:
                if offset + 16 > len(first_msg):
                    return False
                host = ':'.join(f'{(first_msg[j] << 8) + first_msg[j + 1]:04x}'
                                for j in range(offset, offset + 16, 2))
                offset += 16
            else:
                return False

            if offset + 2 > len(first_msg):
                return False
            port = struct.unpack('!H', first_msg[offset:offset + 2])[0]
            offset += 2

            if is_blocked_domain(host):
                await websocket.close()
                return False

            resolved_host = await resolve_host(host)
            try:
                reader, writer = await asyncio.open_connection(resolved_host, port)
                if offset < len(first_msg):
                    writer.write(first_msg[offset:])
                    await writer.drain()

                async def forward_ws_to_tcp():
                    try:
                        async for msg in websocket:
                            if msg.type == aiohttp.WSMsgType.BINARY:
                                writer.write(msg.data)
                                await writer.drain()
                    except Exception:
                        pass
                    finally:
                        try:
                            writer.close()
                            await writer.wait_closed()
                        except Exception:
                            pass

                async def forward_tcp_to_ws():
                    try:
                        while True:
                            data = await reader.read(4096)
                            if not data:
                                break
                            await websocket.send_bytes(data)
                    except Exception:
                        pass

                await asyncio.gather(forward_ws_to_tcp(), forward_tcp_to_ws())
            except Exception as e:
                if DEBUG:
                    logger.error(f"Connection error: {e}")
            return True
        except Exception as e:
            if DEBUG:
                logger.error(f"Shadowsocks handler error: {e}")
            return False


# ==================== HTTP / WebSocket 处理 ====================
async def websocket_handler(request):
    ws = web.WebSocketResponse()
    await ws.prepare(request)
    path = request.path

    if f'/{WSPATH}' not in path:
        await ws.close()
        return ws

    proxy = ProxyHandler(UUID.replace('-', ''))

    try:
        first_msg = await asyncio.wait_for(ws.receive(), timeout=5)
        if first_msg.type != aiohttp.WSMsgType.BINARY:
            await ws.close()
            return ws
        msg_data = first_msg.data

        if len(msg_data) > 17 and msg_data[0] == 0:
            if await proxy.handle_vless(ws, msg_data):
                return ws
        if len(msg_data) >= 58:
            if await proxy.handle_trojan(ws, msg_data):
                return ws
        if len(msg_data) > 0 and msg_data[0] in (1, 3, 4):
            if await proxy.handle_shadowsocks(ws, msg_data):
                return ws

        await ws.close()
    except asyncio.TimeoutError:
        await ws.close()
    except Exception as e:
        if DEBUG:
            logger.error(f"WebSocket handler error: {e}")
        await ws.close()
    return ws


async def http_handler(request):
    if request.path == '/':
        try:
            with open('index.html', 'r', encoding='utf-8') as f:
                content = f.read()
            return web.Response(text=content, content_type='text/html')
        except Exception:
            return web.Response(text='Hello world!', content_type='text/html')

    if request.path == '/healthz':
        return web.Response(text='ok', content_type='text/plain')

    if request.path == f'/{SUB_PATH}':
        await get_isp()
        await get_ip()

        name_part = f"{NAME}-{ISP}" if NAME else ISP
        tls_param = 'tls' if Tls == 'tls' else 'none'
        ss_tls_param = 'tls;' if Tls == 'tls' else ''

        vless_url = (f"vless://{UUID}@{CurrentDomain}:{CurrentPort}"
                     f"?encryption=none&security={tls_param}&sni={CurrentDomain}"
                     f"&fp=chrome&type=ws&host={CurrentDomain}&path=%2F{WSPATH}#{name_part}")
        trojan_url = (f"trojan://{UUID}@{CurrentDomain}:{CurrentPort}"
                      f"?security={tls_param}&sni={CurrentDomain}&fp=chrome"
                      f"&type=ws&host={CurrentDomain}&path=%2F{WSPATH}#{name_part}")
        ss_method_password = base64.b64encode(f"none:{UUID}".encode()).decode()
        ss_url = (f"ss://{ss_method_password}@{CurrentDomain}:{CurrentPort}"
                  f"?plugin=v2ray-plugin;mode%3Dwebsocket;host%3D{CurrentDomain}"
                  f";path%3D%2F{WSPATH};{ss_tls_param}sni%3D{CurrentDomain}"
                  f";skip-cert-verify%3Dtrue;mux%3D0#{name_part}")

        subscription = f"{vless_url}\n{trojan_url}\n{ss_url}"
        base64_content = base64.b64encode(subscription.encode()).decode()
        return web.Response(text=base64_content + '\n', content_type='text/plain')

    return web.Response(status=404, text='Not Found\n')


# ==================== 自保活（不依赖第三方） ====================
async def self_keepalive():
    if not AUTO_ACCESS:
        return
    url = f"https://{(PUBLIC_DOMAIN or DOMAIN)}/healthz"
    logger.info(f'Self-keepalive enabled, pinging {url} every 5 min')
    while True:
        await asyncio.sleep(300)
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url, timeout=10) as resp:
                    logger.info(f'keepalive -> {resp.status}')
        except Exception as e:
            logger.warning(f'keepalive error: {e}')


# ==================== 主函数 ====================
async def main():
    app = web.Application()
    app.router.add_get('/', http_handler)
    app.router.add_get(f'/{SUB_PATH}', http_handler)
    app.router.add_get('/healthz', http_handler)
    app.router.add_get(f'/{WSPATH}', websocket_handler)

    runner = web.AppRunner(app)
    await runner.setup()
    # 主监听端口（Cloudflare Argo 隧道目标 = ARGO_PORT）
    site = web.TCPSite(runner, '0.0.0.0', PORT)
    await site.start()
    bound_ports = [PORT]
    # 额外绑定 a9s 平台分配端口（用于平台健康检查与默认路由），避免只监听 ARGO_PORT 导致平台探活失败
    if A9S_PORT and A9S_PORT != PORT:
        try:
            site2 = web.TCPSite(runner, '0.0.0.0', A9S_PORT)
            await site2.start()
            bound_ports.append(A9S_PORT)
        except Exception as e:
            logger.warning(f"无法绑定 a9s 端口 {A9S_PORT}: {e}")
    await get_ip()

    logger.info(f"Public IP/Domain: {CurrentDomain}")
    logger.info(f"WS path: /{WSPATH} | SUB path: /{SUB_PATH}")
    logger.info(f"server is running on ports {bound_ports}")

    if AUTO_ACCESS:
        asyncio.create_task(self_keepalive())

    try:
        await asyncio.Future()
    except KeyboardInterrupt:
        pass
    finally:
        await runner.cleanup()


if __name__ == '__main__':
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nServer stopped by user")
