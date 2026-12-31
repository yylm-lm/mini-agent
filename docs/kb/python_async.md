# Python asyncio 速记

- 事件循环负责调度协程，`await` 让出控制权，适合 IO 密集型场景。
- `asyncio.gather` 可以并发执行多个协程；`asyncio.create_task` 把协程包装成任务。
- 不要在协程里直接调用阻塞函数（如 `time.sleep`、同步网络请求），应使用 `asyncio.sleep` 或 `run_in_executor`。
- `asyncio.timeout` 可以给一段协程设置超时，超时后抛出 `TimeoutError`。
- 多个协程共享状态时要注意竞态，必要时使用 `asyncio.Lock`。
