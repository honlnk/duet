/**
 * useWebSocket —— 通用 WebSocket 连接 composable
 *
 * v3 清场后收敛为协议无关的连接管理：自动重连（1.5s）、用户主动 close 不重连。
 * 房间通道的具体消息协议在阶段 5 定义；通过泛型约束出入参类型。
 */
import { ref } from 'vue'

export interface WsHandlers<In, Out> {
  onEvent: (msg: In) => void
  onClose?: () => void
}

export function useWebSocket<In = { type: string }, Out = { type: string }>() {
  const connected = ref(false)
  let ws: WebSocket | null = null
  let closedByUser = false
  let reconnectTimer: ReturnType<typeof setTimeout> | null = null
  let url = ''
  let handlers: WsHandlers<In, Out> | null = null

  function open(target: string, h: WsHandlers<In, Out>) {
    url = target
    handlers = h
    closedByUser = false
    doOpen()
  }

  function doOpen() {
    if (!url) return
    ws = new WebSocket(url)

    ws.onopen = () => {
      connected.value = true
    }

    ws.onmessage = (ev) => {
      try {
        const msg = JSON.parse(ev.data as string) as In
        handlers?.onEvent(msg)
      } catch {
        /* 忽略解析错误 */
      }
    }

    ws.onclose = () => {
      connected.value = false
      handlers?.onClose?.()
      if (!closedByUser) {
        // 意外断开，自动重连
        if (reconnectTimer) clearTimeout(reconnectTimer)
        reconnectTimer = setTimeout(doOpen, 1500)
      }
    }

    ws.onerror = () => {
      // 错误后由 onclose 兜底重连
    }
  }

  function send(msg: Out) {
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify(msg))
    }
  }

  function close() {
    closedByUser = true
    if (reconnectTimer) {
      clearTimeout(reconnectTimer)
      reconnectTimer = null
    }
    if (ws) {
      ws.close()
      ws = null
    }
    connected.value = false
  }

  return { connected, open, send, close }
}
