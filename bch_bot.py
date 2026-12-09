import os
import threading
import uvicorn
from fastapi.middleware.wsgi import WSGIMiddleware

# Импортируем старого бота из файла bot.py
import bot as igrik_bot 
# Импортируем нового бота
from bch_bot import app as fastapi_app

# Говорим серверу: "Всё, что идет на /igrik, отправляй старому боту"
fastapi_app.mount("/igrik", WSGIMiddleware(igrik_bot.app))

def run_igrik():
    print("Запуск бота Игрик в фоне...")
    igrik_bot.bot.infinity_polling()

if __name__ == "__main__":
    # Запускаем опрос сообщений для Игрика в отдельном потоке
    threading.Thread(target=run_igrik, daemon=True).start()
    
    # Запускаем новый сервер (он внутри запустит и бота БЧ)
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run(fastapi_app, host="0.0.0.0", port=port)
