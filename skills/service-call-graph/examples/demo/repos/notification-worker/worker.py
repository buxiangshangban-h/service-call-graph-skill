import requests

def notify():
    return requests.post("https://api.example.com/users/1/notify")
