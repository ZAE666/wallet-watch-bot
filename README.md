# wallet-watch-bot**钱包余额变动 → Telegram 实时推送**

盯住任意地址的原生币余额，进出账立刻推送，附带对方地址、区块高度和区块浏览器直链。

```
🟢 转入 19.032641 ETH
地址 0xf30ba13e…0f0eb0（测试高频）
余额 111,669.44 → 111,688.47
区块 26,545,180

0xabc123…9f21  → 我   0xf30ba1…0f0eb0   19.032641
```

## 特性

* **8 条 EVM 链**，公共节点，无需注册、无需 API Key
* **单文件 380 行**，唯一依赖 `python-telegram-bot`
* **省流量**：空闲时每 30 秒一次 `eth\_getBalance`（约 200 字节），仅动账时回扫区块
* **私有**：只响应 `OWNER\_ID`，其他人发消息直接拒绝
* **token 与代码分离**，配置放 `config.env`，源码可公开分享

## 支持链

|链|SYMBOL|
|-|-|
|Ethereum|ETH|
|BSC|BNB|
|Base|ETH|
|Polygon|POL|
|Arbitrum|ETH|
|Optimism|ETH|
|Avalanche|AVAX|
|Sepolia|ETH|

## 实现要点

按 `POLL\_SECONDS` 轮询 `eth\_getBalance` 比对余额，变化后回扫最近 `MAX\_BLOCK\_SCAN` 个区块，
筛出 `from` / `to` 命中的交易再推送。

不使用 `eth\_subscribe`：多数免费公共节点不开放 WebSocket 订阅。
不扫描全链：带完整交易的以太坊区块约 600–800 KB，移动端流量与电量无法承受。

## 限制

* 一条链一个实例
* 仅原生币，不含 ERC20
* 同一周期内进出等额（净额为 0）不触发
* 不支持 Solana / Bitcoin

## 依赖

Python 3.9+ · `python-telegram-bot`

配置项见 `config.env.example`。

## License

MIT

