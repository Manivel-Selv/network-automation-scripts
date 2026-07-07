from flask import Flask, request, jsonify, render_template
import dns.resolver

app = Flask(__name__)

DNS_SERVER = '10.16.204.52'
DNS_ZONE = 'carmax.org'


def resolve_dns(name, record_type):
    resolver = dns.resolver.Resolver()
    resolver.nameservers = [DNS_SERVER]

    try:
        answers = resolver.resolve(name, record_type)
        return {
            "found": True,
            "records": [ans.to_text() for ans in answers]
        }
    except dns.resolver.NoAnswer:
        return {
            "found": False,
            "records": [],
            "error": "No answer"
        }
    except dns.resolver.NXDOMAIN:
        return {
            "found": False,
            "records": [],
            "error": "Hostname does not exist"
        }
    except dns.resolver.Timeout:
        return {
            "found": False,
            "records": [],
            "error": "DNS query timed out"
        }
    except Exception as e:
        return {
            "found": False,
            "records": [],
            "error": str(e)
        }


@app.route('/')
def home():
    return render_template('index.html')


@app.route('/validate', methods=['POST'])
def validate():
    data = request.get_json()
    hostname = data.get('hostname', '').strip().lower()

    if not hostname:
        return jsonify({'error': 'No hostname provided'}), 400

    if hostname.endswith('.' + DNS_ZONE):
        hostname = hostname[:-(len(DNS_ZONE) + 1)]

    fqdn = f"{hostname}.{DNS_ZONE}"

    results = {
        'A': resolve_dns(fqdn, 'A'),
        'CNAME': resolve_dns(fqdn, 'CNAME')
    }

    return jsonify({
        'hostname': fqdn,
        'results': results
    })


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000, debug=True)